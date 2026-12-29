"""Resize "Generic" servers on E2E Networks from Press. Local Duocron change.

E2E is not a Press cloud provider, so Press cannot resize anything on these servers by itself.

Volume: ask E2E to grow the one volume attached to a server, then grow the ext4 filesystem on it.
A volume cannot be made smaller again. Growing a volume never reboots the server.

Plan: copy E2E's plans into Server Plans, and upgrade a server from the Change Plan button.
An upgrade powers the server off, so every site using it is down until it is back.

E2E bills the new size or plan.

After a fresh install:
  bench --site <site> execute press.press.doctype.server.e2e.create_settings_fields
  bench --site <site> execute press.press.doctype.server.e2e.sync_plans
"""

from __future__ import annotations

import re
import time

import frappe
import requests
from frappe import _
from frappe.utils import add_days, cint, flt, now_datetime
from frappe.utils.password import get_decrypted_password

from press.press.doctype.ansible_console.ansible_console import AnsibleAdHoc
from press.runner import Ansible
from press.utils import log_error

API_URL = "https://api.e2enetworks.com/myaccount/api/v1/"
LOCATION = "Chennai"
MAX_INCREMENT_GB = 500
WAIT_TRIES = 30
WAIT_SECONDS = 10
POWER_TRIES = 30  # 5 minutes
UPGRADE_TRIES = 120  # 20 minutes
BOOT_TRIES = 60  # 10 minutes

PLAN_SERIES = {"Server": "C3", "Database Server": "M3"}
PLAN_LABELS = {"Server": "App", "Database Server": "DB"}
PLAN_TYPE_TITLE = "E2E"
OS_VERSION = "22.04"
INR_PER_USD = 85  # only for price_usd, which Press uses to sort plans and to see that they are paid

# What must still be there after an upgrade. No Jinja braces: Ansible would fill them in.
STATE_COMMAND = (
	"echo cpus=$(nproc); echo memory_kb=$(awk '/MemTotal/ {print $2}' /proc/meminfo); "
	"for s in docker mariadb nginx supervisor redis-server; do "
	"systemctl is-active --quiet $s && echo service=$s; done; "
	"for c in $(docker ps 2>/dev/null | awk 'NR>1 {print $NF}'); do echo container=$c; done; "
	"for p in $(supervisorctl status | awk '$2 == \"RUNNING\" {print $1}'); do echo program=$p; done; "
	"findmnt -n /home/frappe/benches >/dev/null && echo volume=mounted; true"
)


class E2EError(frappe.ValidationError):
	pass


def customer_price(e2e_price: float) -> float:
	"""Monthly price customers see and pay: E2E's price times "E2E Price Multiplier" in Press Settings."""
	multiplier = 0
	if frappe.get_meta("Press Settings").has_field("e2e_price_multiplier"):
		multiplier = flt(frappe.db.get_single_value("Press Settings", "e2e_price_multiplier"))
	return flt(flt(e2e_price) * (multiplier or 1), 2)


class E2EClient:
	def __init__(self, project_id: str, api_key: str, api_token: str):
		self.project_id = project_id
		self._api_key = api_key
		self._api_token = api_token.strip().removeprefix("Bearer ").strip()

	def request(self, method: str, path: str, body: dict | None = None, query: dict | None = None):
		# "secret_" keeps Frappe's traceback logger from printing these
		secret_params = {"apikey": self._api_key, "project_id": self.project_id, "location": LOCATION}
		if method == "GET":
			secret_params["per_page"] = 100
		secret_params.update(query or {})
		secret_headers = {"Authorization": f"Bearer {self._api_token}"}
		try:
			response = requests.request(
				method,
				API_URL + path,
				params=secret_params,
				headers=secret_headers,
				json=body,
				timeout=30 if method == "GET" else 180,
			)
			data = response.json()
		except (requests.RequestException, ValueError) as e:
			# The error text holds the request URL, which holds the API key: do not pass it on
			raise E2EError(f"E2E {method} {path} failed: {type(e).__name__}") from None
		if not isinstance(data, dict) or not response.ok or data.get("code", 200) not in (200, 201):
			message = str(data.get("message") or data.get("errors") or "") if isinstance(data, dict) else ""
			raise E2EError(f"E2E {method} {path} failed: HTTP {response.status_code} {message[:300]}")
		return data.get("data")


def _credentials() -> tuple[str, str, str] | None:
	if not frappe.get_meta("Press Settings").has_field("e2e_api_token"):
		return None
	project_id = frappe.db.get_single_value("Press Settings", "e2e_project_id")
	secrets = [
		get_decrypted_password("Press Settings", "Press Settings", field, raise_exception=False)
		for field in ("e2e_api_key", "e2e_api_token")
	]
	if not project_id or not all(secrets):
		return None
	return str(project_id).strip(), secrets[0], secrets[1]


def is_configured() -> bool:
	return bool(_credentials())


def get_client() -> E2EClient:
	credentials = _credentials()
	if not credentials:
		raise E2EError("Fill in the E2E project ID, API key and API token in Press Settings")
	return E2EClient(*credentials)


def _size_in_gb(size_string: str) -> int:
	match = re.fullmatch(r"\s*(\d+(?:\.\d+)?)\s*(GB|TB)\s*", size_string or "")
	if not match:
		raise E2EError(f"Cannot read the volume size from E2E: {size_string!r}")
	return round(float(match.group(1)) * (1000 if match.group(2) == "TB" else 1))


def find_node(server, client: E2EClient) -> dict:
	"""The E2E node that has this server's IP addresses."""
	nodes = [
		node
		for node in client.request("GET", "nodes/")
		if node.get("private_ip_address") == server.private_ip and node.get("public_ip_address") == server.ip
	]
	if len(nodes) != 1:
		raise E2EError(f"Found {len(nodes)} E2E servers with the IP addresses of {server.name}")
	return nodes[0]


def find_volume(server, client: E2EClient) -> dict:
	"""The one volume attached to the E2E node of this server."""
	node = find_node(server, client)
	volumes = [
		volume
		for volume in client.request("GET", "block_storage/")
		if ((volume.get("vm_detail") or {}).get("node_id") or {}).get("id") == node["id"]
	]
	if not volumes:
		raise E2EError(f"{server.name} has no attached volume. Resize its disk in the E2E console.")
	if len(volumes) > 1:
		raise E2EError(f"{server.name} has {len(volumes)} volumes. Resize the right one in the E2E console.")

	volume = volumes[0]
	if volume.get("status") != "Attached":
		raise E2EError(f"Volume {volume.get('name')} is {volume.get('status')}, not Attached")
	details = client.request("GET", f"block_storage/{volume['block_id']}/")
	if details.get("snapshot_exist") is not False:
		raise E2EError(f"Volume {volume['name']} has a snapshot. E2E cannot resize it until that is deleted.")
	return volume


def plan_upgrade(server, increment: int, client: E2EClient) -> dict:
	"""Check everything on the E2E side and return the request that would grow the volume."""
	increment = cint(increment)
	if not 0 < increment <= MAX_INCREMENT_GB:
		raise E2EError(f"Choose between 1 and {MAX_INCREMENT_GB} GB")
	volume = find_volume(server, client)
	current = _size_in_gb(volume.get("size_string"))
	return {
		"current_gb": current,
		"new_gb": current + increment,
		"block_id": volume["block_id"],
		"path": f"block_storage/{volume['block_id']}/vm/upgrade/",
		"body": {
			"vm_id": volume["vm_detail"]["vm_id"],
			"block_storage_size": current + increment,
			"name": volume["name"],
		},
	}


def _run_on(server, command: str, host: str | None = None) -> str:
	# raw_params: otherwise Ansible reads the words with "=" as settings of the module
	result = AnsibleAdHoc(sources=f"{host or server.name},").run(command, raw_params=True)
	if not result or result[0].get("status") != "Success":
		raise E2EError(f"Command failed on {server.name}: {command}")
	return result[0].get("output") or ""


def _disks(server) -> dict[str, int]:
	"""Whole disks that carry an ext4 filesystem without a partition table, with their size in bytes."""
	rows = [line.split() for line in _run_on(server, "lsblk -bdnro NAME,TYPE,FSTYPE,SIZE").splitlines()]
	return {f"/dev/{r[0]}": int(r[3]) for r in rows if len(r) == 4 and r[1] == "disk" and r[2] == "ext4"}


def find_device(server, size_gb: int) -> str:
	devices = [device for device, size in _disks(server).items() if abs(size / 1e9 - size_gb) < 1]
	if len(devices) != 1:
		raise E2EError(f"Found {len(devices)} ext4 disks of {size_gb} GB on {server.name}, expected one")
	return devices[0]


def _filesystem_bytes(server, device: str) -> int:
	sizes = _run_on(server, f"findmnt -bnro SIZE --source {device}").split()
	if not sizes:
		raise E2EError(f"{device} is not mounted on {server.name}")
	return int(sizes[0])


def dry_run(server_type: str, server_name: str, increment: int, client: E2EClient | None = None) -> dict:
	"""Every check, without changing anything."""
	server = frappe.get_doc(server_type, server_name)
	plan = plan_upgrade(server, increment, client or get_client())
	plan["device"] = find_device(server, plan["current_gb"])
	plan["filesystem_bytes"] = _filesystem_bytes(server, plan["device"])
	return plan


def _wait_until(check, failure: str, tries: int | None = None):
	"""Poll until check() is true. A failed poll is tried again: E2E and SSH fail while busy."""
	last_error = ""
	for _attempt in range(tries or WAIT_TRIES):
		try:
			if check():
				return
		except E2EError as e:
			last_error = f" (last error: {e})"
		time.sleep(WAIT_SECONDS)
	raise E2EError(failure + last_error)


def resize_volume(server_type: str, server_name: str, increment: int, client: E2EClient | None = None):
	"""Background job: grow the volume at E2E, then the filesystem on the server."""
	server = frappe.get_doc(server_type, server_name)
	sent, device = False, None
	try:
		client = client or get_client()
		plan = plan_upgrade(server, increment, client)
		device = find_device(server, plan["current_gb"])
		before = _filesystem_bytes(server, device)

		sent = True
		client.request("PUT", plan["path"], plan["body"])

		_wait_until(
			lambda: _size_in_gb(find_volume(server, client).get("size_string")) == plan["new_gb"],
			f"E2E does not report {plan['new_gb']} GB yet",
		)
		_wait_until(
			lambda: _disks(server).get(device, 0) >= plan["new_gb"] * 1e9 * 0.999,
			f"{server_name} still sees the old size of {device}. It may need a power cycle.",
		)

		play = Ansible(
			playbook="extend_ec2_volume.yml",
			server=server,
			user=server._ssh_user(),
			port=server._ssh_port(),
			variables={"restart_mariadb": False, "device": device},
		).run()
		grown = _filesystem_bytes(server, device) - before
		if play.status != "Success" or grown < cint(increment) * 1e9 * 0.9:
			raise E2EError(f"The filesystem on {device} did not grow")

		server.add_comment(
			"Info", f"Volume grown from {plan['current_gb']} GB to {plan['new_gb']} GB on E2E ({device})."
		)
	except Exception as e:
		hint = ""
		if sent:
			hint = (
				" The resize was already sent to E2E and may be billed: check the size in the E2E console"
				f" before trying again. To grow only the filesystem, run resize2fs {device} on the server."
			)
		server.add_comment("Info", f"Volume resize failed: {e}{hint}")
		log_error("E2E Volume Resize Error", server=server_name)
		frappe.db.commit()
		raise


def request_resize(app_server, target: str, increment: int, is_auto_triggered: bool = False):
	"""Called by the dashboard's Increase Storage button."""
	frappe.only_for("System Manager")
	if is_auto_triggered:
		frappe.throw(_("E2E volumes are never resized automatically"))

	if target == app_server.name:
		server = app_server
	else:
		server = frappe.get_doc("Database Server", target)
		server.check_permission("write")

	plan_upgrade(server, increment, get_client())  # show problems in the dialog, before queueing
	job = frappe.enqueue(
		"press.press.doctype.server.e2e.resize_volume",
		queue="long",
		timeout=1200,
		job_id=f"e2e_resize||{target}",
		deduplicate=True,
		server_type=server.doctype,
		server_name=target,
		increment=cint(increment),
	)
	if not job:
		frappe.throw(_("A resize of this server is already running"))


def list_plans(client: E2EClient, os_version: str = OS_VERSION, location: str = LOCATION) -> dict[str, dict]:
	"""E2E's Ubuntu plans, by plan name (C3.16GB), with live prices."""
	query = {"category": "Ubuntu", "os": "Ubuntu", "osversion": os_version, "location": location}
	rows = client.request("GET", "images/", query=query)
	plans = {}
	for row in rows:
		specs = row.get("specs") or {}
		plans[row["name"]] = {
			"name": row["name"],
			"sku": row["plan"],
			"image": row["image"],
			"series": specs.get("series"),
			"vcpu": cint(specs.get("cpu")),
			"memory_gb": flt(specs.get("ram")),
			"disk_gb": cint(specs.get("disk_space")),
			"price_inr": flt(specs.get("price_per_month"), 2),
			"available": bool(row.get("available_inventory_status")),
		}
	return plans


def _plan_name(server_type: str, e2e_plan: str) -> str:
	return f"E2E-{PLAN_LABELS[server_type]}-{e2e_plan}"


def _record_plan(server, e2e_plan: str):
	"""Point the server's Press records at the plan it has on E2E. Changes nothing on E2E."""
	name = _plan_name(server.doctype, e2e_plan)
	server.reload()
	if server.plan == name or not frappe.db.exists("Server Plan", name):
		return
	if server.subscription:
		server._change_plan(frappe.get_doc("Server Plan", name))
	else:
		server.create_subscription(name)


def save_plan(server_type: str, plan: dict) -> str:
	"""Create or update the Server Plan of one E2E plan. Returns its name."""
	cluster = frappe.db.get_value("Cluster", {"cloud_provider": "Generic"})
	plan_type = frappe.db.get_value("Server Plan Type", {"title": PLAN_TYPE_TITLE})
	if not plan_type:
		plan_type = (
			frappe.get_doc(
				{
					"doctype": "Server Plan Type",
					"title": PLAN_TYPE_TITLE,
					"description": "E2E Networks plans",
					"order_in_list": 1,
				}
			)
			.insert()
			.name
		)
	# Press copies the cluster's provider onto each plan, and that record has to exist
	if not frappe.db.exists("Cloud Provider", "Generic"):
		provider = frappe.get_doc({"doctype": "Cloud Provider", "title": "E2E Networks"})
		provider.flags.ignore_mandatory = True  # no logo
		provider.insert(set_name="Generic")

	name = _plan_name(server_type, plan["name"])
	price = customer_price(plan["price_inr"])
	exists = frappe.db.exists("Server Plan", name)
	doc = frappe.get_doc("Server Plan", name) if exists else frappe.new_doc("Server Plan")
	doc.update(
		{
			"enabled": 1,
			"server_type": server_type,
			"cluster": cluster,
			"title": plan["name"],
			"instance_type": plan["name"],
			"vcpu": plan["vcpu"],
			"memory": round(plan["memory_gb"] * 1024),
			"disk": plan["disk_gb"],
			"price_inr": price,
			"price_usd": flt(price / INR_PER_USD, 2),
			"platform": "x86_64",
			"plan_type": plan_type,
			"machine_unavailable": 0 if plan["available"] else 1,
			"ignore_machine_availability_sync": 1,
		}
	)
	if not doc.roles:
		doc.append("roles", {"role": "System Manager"})  # Press hides plans without a role
	if exists:
		doc.save()
	else:
		doc.insert(set_name=name)
	return name


def sync_plans(client: E2EClient | None = None) -> list[str]:
	"""Copy E2E's plans and prices into Server Plans, and record the plan each server really has.

	Only changes Press records. Safe to run again, for example after a price change.
	"""
	client = client or get_client()
	names = []
	e2e_plans = list_plans(client)
	for server_type, series in PLAN_SERIES.items():
		names += [save_plan(server_type, plan) for plan in e2e_plans.values() if plan["series"] == series]

	for server_type in PLAN_SERIES:
		for server_name in frappe.get_all(server_type, {"provider": "Generic", "status": "Active"}, pluck="name"):
			server = frappe.get_doc(server_type, server_name)
			try:
				node = client.request("GET", f"nodes/{find_node(server, client)['id']}/")
			except E2EError as e:
				print(f"Plan of {server_name} not recorded: {e}")
				continue
			_record_plan(server, node["plan"])
	return names


def _node(client: E2EClient, node_id: int) -> dict:
	return client.request("GET", f"nodes/{node_id}/")


def _server_group(server) -> list:
	"""The server and, for a database server, the app servers whose sites use it."""
	servers = [server]
	if server.doctype == "Database Server":
		filters = {"database_server": server.name, "status": ("!=", "Archived")}
		servers += [frappe.get_doc("Server", name) for name in frappe.get_all("Server", filters, pluck="name")]
	return servers


def _check_idle(servers: list):
	for server in servers:
		if server.halt_agent_jobs:
			raise E2EError(f"Agent jobs are halted on {server.name}: another operation may be running")
		if frappe.db.exists(
			"Agent Job",
			{
				"server": server.name,
				"status": ("in", ("Undelivered", "Pending", "Running")),
				"creation": (">", add_days(now_datetime(), -2)),
			},
		):
			raise E2EError(f"A job is running on {server.name}. Try again when it has finished.")
		if server.doctype == "Server" and frappe.db.exists(
			"Deploy Candidate Build",
			{"build_server": server.name, "status": ("in", ("Pending", "Preparing", "Running"))},
		):
			raise E2EError(f"A bench is being built on {server.name}. Try again when it has finished.")


def plan_change(server, plan_name: str, client: E2EClient) -> dict:
	"""Every check for an upgrade, and the request that would do it. Changes nothing."""
	plan_doc = frappe.get_doc("Server Plan", plan_name)
	if plan_doc.server_type != server.doctype or not plan_doc.enabled:
		raise E2EError(f"{plan_name} is not a plan for this server")

	node_id = find_node(server, client)["id"]
	node = _node(client, node_id)
	if node.get("status") != "Running":
		raise E2EError(f"{server.name} is {node.get('status')} on E2E, not Running")
	if not node.get("is_upgradable") or node.get("is_locked"):
		raise E2EError(f"E2E does not allow an upgrade of {server.name}: it is locked or not upgradable")
	if node.get("committed_info"):
		raise E2EError(f"{server.name} is on a committed plan. Change it in the E2E console.")

	plans = list_plans(client, (node.get("os_info") or {}).get("version") or OS_VERSION)
	current, target = plans.get(node.get("plan")), plans.get(plan_doc.instance_type)
	if not current or not target:
		raise E2EError(f"E2E does not list the plan {plan_doc.instance_type if current else node.get('plan')}")
	if not target["available"]:
		raise E2EError(f"E2E has no {target['name']} available right now")
	if target["series"] != current["series"]:
		raise E2EError(f"Choose a {current['series']} plan")
	sizes = ("vcpu", "memory_gb", "disk_gb")
	if any(target[k] < current[k] for k in sizes) or all(target[k] == current[k] for k in sizes):
		raise E2EError(f"Only a bigger plan than {current['name']} can be chosen")
	_check_idle(_server_group(server))

	return {
		"node_id": node_id,
		"current": current,
		"target": target,
		"path": f"nodes/upgrade/{node_id}",
		"body": {"plan": target["sku"], "image": target["image"]},
	}


def _set_halted(servers: list, halted: bool):
	for server in servers:
		frappe.db.set_value(server.doctype, server.name, "halt_agent_jobs", halted)
	frappe.db.commit()


def _power_on(client: E2EClient, node_id: int):
	def running():
		if _node(client, node_id).get("status") == "Running":
			return True
		client.request("PUT", f"nodes/{node_id}/actions/", {"type": "power_on"})
		return False

	_wait_until(running, "The server did not start. Start it in the E2E console.", POWER_TRIES)


def _state(server) -> set[str]:
	return set(_run_on(server, STATE_COMMAND).split())


def _missing(before: set[str], after: set[str], target: dict) -> list[str]:
	values = dict(line.split("=", 1) for line in after if "=" in line)
	problems = sorted(
		f"{line} is missing" for line in before - after if line.startswith(("service=", "container=", "program=", "volume="))
	)
	if cint(values.get("cpus")) < target["vcpu"]:
		problems.append(f"the server has {values.get('cpus')} CPUs, expected {target['vcpu']}")
	if cint(values.get("memory_kb")) < target["memory_gb"] * 1e6 * 0.9:
		problems.append(f"the server has less than {target['memory_gb']:g} GB of memory")
	return problems


def _wait_for_server(server, before: set[str], target: dict) -> list[str]:
	"""Wait for SSH and for everything that ran before. Returns what is still missing."""
	problems = None

	def all_back():
		nonlocal problems
		problems = _missing(before, _state(server), target)
		return not problems

	try:
		_wait_until(all_back, "", BOOT_TRIES)
	except E2EError:
		if problems is None:
			raise E2EError(f"{server.name} does not answer over SSH") from None
	return problems


def change_node_plan(server_type: str, server_name: str, plan_name: str, client: E2EClient | None = None):
	"""Background job: power the node off, upgrade it at E2E, power it on, check it."""
	server = frappe.get_doc(server_type, server_name)
	halted, change = [], None
	powered_off = sent = False
	try:
		client = client or get_client()
		change = plan_change(server, plan_name, client)
		node_id, target = change["node_id"], change["target"]
		before = _state(server)

		halted = _server_group(server)
		_set_halted(halted, True)
		powered_off = True
		client.request("PUT", f"nodes/{node_id}/actions/", {"type": "power_off"})
		_wait_until(
			lambda: _node(client, node_id).get("status") == "Powered off",
			"The server did not power off",
			POWER_TRIES,
		)

		sent = True
		client.request("PUT", change["path"], change["body"])
		_wait_until(
			lambda: _node(client, node_id).get("plan") == target["name"],
			f"E2E does not report the plan {target['name']} yet",
			UPGRADE_TRIES,
		)
		_power_on(client, node_id)
		problems = _wait_for_server(server, before, target)
		_record_plan(server, target["name"])

		message = (
			f"Upgraded from {change['current']['name']} to {target['name']} on E2E. "
			"The MariaDB buffer pool and the worker counts were not changed."
		)
		if problems:
			message += " CHECK THE SERVER: " + "; ".join(problems) + "."
			log_error("E2E Plan Change Check", server=server_name, problems=problems)
		server.add_comment("Info", message)
		frappe.db.commit()
	except Exception as e:
		frappe.db.rollback()
		notes = [f"Plan change failed: {e}."]
		if powered_off:
			try:
				_power_on(client, change["node_id"])
				notes.append("E2E shows the server as running: check its sites.")
			except Exception as start_error:
				notes.append(f"IMPORTANT: {start_error}")
		if sent:
			try:
				actual = _node(client, change["node_id"]).get("plan")
				if actual == change["target"]["name"]:
					_record_plan(server, actual)
					notes.append(f"E2E shows the new plan {actual}: it is billed and now recorded in Press.")
				else:
					notes.append(f"E2E shows the plan {actual}. Check the E2E console before trying again.")
			except Exception:
				notes.append("Could not read the plan from E2E: check the E2E console.")
		server.add_comment("Info", " ".join(notes))
		log_error("E2E Plan Change Error", server=server_name)
		frappe.db.commit()
		raise
	finally:
		if halted:
			_set_halted(halted, False)


def request_plan_change(server, plan_name: str):
	"""Called by the dashboard's Change Plan button."""
	frappe.only_for("System Manager")
	if server.doctype not in PLAN_SERIES:
		frappe.throw(_("Change the plan of this server in the E2E console"))
	plan_change(server, plan_name, get_client())  # show problems in the dialog, before queueing
	job = frappe.enqueue(
		"press.press.doctype.server.e2e.change_node_plan",
		queue="long",
		timeout=3600,
		job_id=f"e2e_plan||{server.name}",
		deduplicate=True,
		server_type=server.doctype,
		server_name=server.name,
		plan_name=plan_name,
	)
	if not job:
		frappe.throw(_("A plan change of this server is already running"))


def create_settings_fields():
	from frappe.custom.doctype.custom_field.custom_field import create_custom_fields

	create_custom_fields(
		{
			"Press Settings": [
				{
					"fieldname": "e2e_section",
					"fieldtype": "Section Break",
					"label": "E2E Networks",
					"insert_after": "github_access_token",
				},
				{
					"fieldname": "e2e_project_id",
					"fieldtype": "Data",
					"label": "E2E Project ID",
					"insert_after": "e2e_section",
				},
				{
					"fieldname": "e2e_api_key",
					"fieldtype": "Password",
					"label": "E2E API Key",
					"insert_after": "e2e_project_id",
				},
				{
					"fieldname": "e2e_api_token",
					"fieldtype": "Password",
					"label": "E2E API Token",
					"insert_after": "e2e_api_key",
					"description": "Needs write access to resize volumes and plans, and to create servers",
				},
				{
					"fieldname": "e2e_price_multiplier",
					"fieldtype": "Float",
					"label": "E2E Price Multiplier",
					"insert_after": "e2e_api_token",
					"description": "Server plan price = E2E price x this. Empty means 1. Run e2e.sync_plans after a change.",
				},
				# Used by the New Server page, see e2e_new.py
				{
					"fieldname": "e2e_catalogue",
					"fieldtype": "Long Text",
					"label": "E2E Catalogue",
					"hidden": 1,
					"insert_after": "e2e_price_multiplier",
				},
				{
					"fieldname": "e2e_new_server_state",
					"fieldtype": "Long Text",
					"label": "E2E New Server State",
					"hidden": 1,
					"insert_after": "e2e_catalogue",
				},
			]
		},
		# Press's own press_settings.json lists a section field twice, so the DocType check fails
		ignore_validate=True,
	)
