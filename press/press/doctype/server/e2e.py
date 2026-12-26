"""Grow the E2E Networks block volume of a "Generic" server from Press. Local Duocron change.

E2E is not a Press cloud provider, so Press cannot resize anything on these servers by itself.
This asks E2E to grow the one volume attached to a server, then grows the ext4 filesystem on it.
A volume cannot be made smaller again, and E2E bills the new size. Nothing here reboots a server.

Rebuild: bench --site <site> execute press.press.doctype.server.e2e.create_settings_fields
"""

from __future__ import annotations

import re
import time

import frappe
import requests
from frappe import _
from frappe.utils import cint
from frappe.utils.password import get_decrypted_password

from press.press.doctype.ansible_console.ansible_console import AnsibleAdHoc
from press.runner import Ansible
from press.utils import log_error

API_URL = "https://api.e2enetworks.com/myaccount/api/v1/"
LOCATION = "Chennai"
MAX_INCREMENT_GB = 500
WAIT_TRIES = 30
WAIT_SECONDS = 10


class E2EError(frappe.ValidationError):
	pass


class E2EClient:
	def __init__(self, project_id: str, api_key: str, api_token: str):
		self.project_id = project_id
		self._api_key = api_key
		self._api_token = api_token.strip().removeprefix("Bearer ").strip()

	def request(self, method: str, path: str, body: dict | None = None):
		# "secret_" keeps Frappe's traceback logger from printing these
		secret_params = {"apikey": self._api_key, "project_id": self.project_id, "location": LOCATION}
		if method == "GET":
			secret_params["per_page"] = 100
		secret_headers = {"Authorization": f"Bearer {self._api_token}"}
		try:
			response = requests.request(
				method, API_URL + path, params=secret_params, headers=secret_headers, json=body, timeout=30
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


def find_volume(server, client: E2EClient) -> dict:
	"""The one volume attached to the E2E node that has this server's IP addresses."""
	nodes = [
		node
		for node in client.request("GET", "nodes/")
		if node.get("private_ip_address") == server.private_ip and node.get("public_ip_address") == server.ip
	]
	if len(nodes) != 1:
		raise E2EError(f"Found {len(nodes)} E2E servers with the IP addresses of {server.name}")

	volumes = [
		volume
		for volume in client.request("GET", "block_storage/")
		if ((volume.get("vm_detail") or {}).get("node_id") or {}).get("id") == nodes[0]["id"]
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


def _run_on(server, command: str) -> str:
	result = AnsibleAdHoc(sources=f"{server.name},").run(command)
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


def _wait_until(check, failure: str):
	for _attempt in range(WAIT_TRIES):
		if check():
			return
		time.sleep(WAIT_SECONDS)
	raise E2EError(failure)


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
					"description": "Needs write access to resize volumes",
				},
			]
		},
		# Press's own press_settings.json lists a section field twice, so the DocType check fails
		ignore_validate=True,
	)
