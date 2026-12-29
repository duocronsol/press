"""Create a database and app server, and a proxy when there is none, on E2E Networks. Local Duocron change.

Press has no E2E provider, so this creates the nodes with E2E's API and then runs Press's own
setup for "Generic" servers: database, proxy, then an app server behind that proxy.

It never deletes a node, and never sends a create request twice. If a step fails, the nodes stay
(and are billed) until they are deleted in the E2E console.
"""

from __future__ import annotations

import base64
import json
import re
import shlex
import socket
from pathlib import Path

import frappe
from frappe import _
from frappe.utils import now_datetime, time_diff_in_seconds

from press.press.doctype.server import e2e
from press.utils import get_current_team, log_error

# E2E API location: name in the E2E console
REGIONS = {"Chennai": "Chennai", "Delhi": "Delhi-NCR"}
CREATE_REGION = e2e.LOCATION  # the management server and registry are there, on E2E's private network
# E2E's instance types: (category, name)
SERIES = {
	"C3": ("Linux Virtual Node", "CPU Intensive 3rd Generation"),
	"E1": ("Linux Virtual Node", "Extensive 1st Generation"),
	"M3": ("Linux Virtual Node", "High Memory 3rd Generation"),
	"SDC3": ("Linux Smart Dedicated Compute", "Smart Dedicated Compute"),
}
NO_DISK_SERIES = ("E1",)  # these come without a disk, which is priced separately
ROLES = (("Database Server", "m", "Database"), ("Server", "f", "Application"))
PROXY_ROLE = ("Proxy Server", "n", "Proxy")
PROXY_PLAN = "C3.8GB"  # one proxy serves every app server of the cluster
SSH_PUBLIC_KEY = "/home/frappe/.ssh/id_ed25519.pub"
AGENT_PATCH = "/home/frappe/press-agent-limits.patch"
JOB_METHOD = "press.press.doctype.server.e2e_new.create_server_pair"
JOB_TIMEOUT = 7200
CATALOGUE_SECONDS = 600


def _get_json(field: str) -> dict:
	if not frappe.get_meta("Press Settings").has_field(field):
		return {}
	return json.loads(frappe.db.get_single_value("Press Settings", field, cache=False) or "{}")


def _set_json(field: str, value: dict):
	frappe.db.set_single_value("Press Settings", field, json.dumps(value), update_modified=False)


def fetch_catalogue(client: e2e.E2EClient) -> dict:
	"""E2E's plans in every region, kept so that the page also opens while E2E does not answer."""
	regions = {
		location: [p for p in e2e.list_plans(client, location=location).values() if p["series"] in SERIES]
		for location in REGIONS
	}
	catalogue = {"fetched": str(now_datetime()), "regions": regions}
	_set_json("e2e_catalogue", catalogue)
	return catalogue


def _catalogue() -> dict:
	stored = _get_json("e2e_catalogue")
	if not e2e.is_configured():
		return stored
	if stored and time_diff_in_seconds(now_datetime(), stored["fetched"]) < CATALOGUE_SECONDS:
		return stored
	try:
		return fetch_catalogue(e2e.get_client())
	except e2e.E2EError:
		log_error("E2E Catalogue Error")
		return stored


def active_proxy() -> str | None:
	"""The proxy new app servers go behind, if there is one already."""
	cluster = frappe.db.get_value("Cluster", {"cloud_provider": "Generic"})
	return frappe.db.get_value("Proxy Server", {"cluster": cluster, "status": "Active", "is_primary": 1})


def _roles() -> list[tuple[str, str, str]]:
	"""What to create, in the order it is set up."""
	database, application = ROLES
	return [database, application] if active_proxy() else [database, PROXY_ROLE, application]


def next_hostnames() -> dict[str, str]:
	"""The first number that is free for every server to be created (m, n, f)."""
	roles = _roles()
	number = 2
	while any(frappe.db.exists(doctype, {"hostname": f"{letter}{number}"}) for doctype, letter, _r in roles):
		number += 1
	return {doctype: f"{letter}{number}" for doctype, letter, _r in roles}


def _enabled() -> bool:
	"""Whether this Press offers the E2E Networks form: E2E is in use and has a "Generic" cluster."""
	if "System Manager" not in frappe.get_roles():
		return False
	if not get_current_team(get_doc=True).servers_enabled:
		return False
	if not (e2e.is_configured() or _get_json("e2e_catalogue")):
		return False
	return bool(frappe.db.exists("Cluster", {"cloud_provider": "Generic", "status": "Active"}))


def _other_page() -> str | None:
	"""Label of the switch to Press's own New Server page. None when that page has nothing to offer."""
	if frappe.db.exists("Cluster", {"cloud_provider": ("!=", "Generic"), "public": 1, "status": "Active"}):
		return "Cloud providers"
	if get_current_team(get_doc=True).hybrid_servers_enabled:
		return "Hybrid server"
	return None


@frappe.whitelist()
def new_server_options() -> dict:
	if not _enabled():
		return {"enabled": False}
	catalogue = _catalogue()
	return {
		"enabled": True,
		"other_page": _other_page(),
		"configured": e2e.is_configured(),
		"fetched": catalogue.get("fetched"),
		# The stored catalogue keeps E2E's own prices
		"plans": {
			region: [{**plan, "price_inr": e2e.customer_price(plan["price_inr"])} for plan in plans]
			for region, plans in catalogue.get("regions", {}).items()
		},
		"regions": [
			{"name": name, "title": title, "can_create": name == CREATE_REGION}
			for name, title in REGIONS.items()
		],
		"series": {
			series: {"category": category, "title": title, "creatable": series not in NO_DISK_SERIES}
			for series, (category, title) in SERIES.items()
		},
		"hostnames": next_hostnames(),
		"proxy": {"needed": not active_proxy(), "plan": PROXY_PLAN},
		"domain": frappe.db.get_single_value("Press Settings", "domain"),
		"last_run": _get_json("e2e_new_server_state"),
	}


def _nodes_by_name(client: e2e.E2EClient) -> dict[str, dict]:
	return {node.get("name"): node for node in client.request("GET", "nodes/")}


def _check_previous_run(client: e2e.E2EClient):
	"""Refuse while a creation is running, or while a failed one still has unused (paid) nodes."""
	state = _get_json("e2e_new_server_state")
	if not state or state.get("status") == "done":
		return
	if state.get("status") == "running" and time_diff_in_seconds(now_datetime(), state["started"]) < JOB_TIMEOUT:
		raise e2e.E2EError("A server creation is already running")
	existing = _nodes_by_name(client)
	left = [
		node["name"]
		for node in state.get("nodes", [])
		if node["name"] in existing
		and frappe.db.get_value(node["doctype"], {"hostname": node["hostname"]}, "status") != "Active"
	]
	if left:
		raise e2e.E2EError(
			f"The last creation did not finish. Delete {', '.join(left)} in the E2E console,"
			" or finish its setup in the desk, first."
		)


def check_plans(app_plan: str, db_plan: str, client: e2e.E2EClient) -> dict[str, dict]:
	"""The live E2E plans for both servers, or why they cannot be created."""
	plans = e2e.list_plans(client)
	chosen = {}
	wanted = [("Server", app_plan), ("Database Server", db_plan)]
	if not active_proxy():
		wanted.append(("Proxy Server", PROXY_PLAN))
	for doctype, name in wanted:
		plan = plans.get(name)
		if not plan or plan["series"] not in SERIES:
			raise e2e.E2EError(f"E2E does not list the plan {name} in {CREATE_REGION}")
		if plan["series"] in NO_DISK_SERIES:
			raise e2e.E2EError(f"{name} has no disk. Create such a server in the E2E console.")
		if not plan["available"]:
			raise e2e.E2EError(f"E2E has no {name} available right now")
		chosen[doctype] = plan
	return chosen


def check_request(title: str, app_plan: str, db_plan: str, client: e2e.E2EClient):
	"""Every check before anything is created."""
	if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9 -]{1,30}", title or ""):
		raise e2e.E2EError("Use 2 to 31 letters, numbers, spaces or - for the name")
	check_plans(app_plan, db_plan, client)
	_check_previous_run(client)
	domain = frappe.db.get_single_value("Press Settings", "domain")
	if not frappe.db.exists("TLS Certificate", {"wildcard": 1, "domain": domain, "status": "Active"}):
		raise e2e.E2EError(f"There is no active wildcard certificate for {domain}")
	if not Path(SSH_PUBLIC_KEY).exists():
		raise e2e.E2EError(f"{SSH_PUBLIC_KEY} is missing")


@frappe.whitelist(methods=["POST"])
def create_e2e_servers(title: str, app_plan: str, db_plan: str):
	"""Called by the Create button. The work is done in the background."""
	frappe.only_for("System Manager")
	title = (title or "").strip()
	check_request(title, app_plan, db_plan, e2e.get_client())
	_set_json(
		"e2e_new_server_state",
		{
			"status": "running",
			"step": "Waiting to start",
			"title": title,
			"started": str(now_datetime()),
			"nodes": [],
		},
	)
	frappe.db.commit()
	job = frappe.enqueue(
		JOB_METHOD,
		queue="long",
		timeout=JOB_TIMEOUT,
		job_id="e2e_new_server",
		deduplicate=True,
		title=title,
		app_plan=app_plan,
		db_plan=db_plan,
		team=get_current_team(),
	)
	if not job:
		frappe.throw(_("A server creation is already running"))


def _step(state: dict, step: str):
	state["step"] = step
	_set_json("e2e_new_server_state", state)
	frappe.db.commit()


def _create_node(client, state: dict, node: dict, plan: dict, ssh_key: str, security_group: int):
	if node["name"] in _nodes_by_name(client):
		raise e2e.E2EError(f"E2E already has a server named {node['name']}")
	# Recorded before the request: a node whose reply is lost must still be known afterwards
	state["nodes"].append({k: node[k] for k in ("doctype", "hostname", "name")})
	_step(state, f"Creating {node['name']} on E2E ({plan['name']})")
	try:
		client.request(
			"POST",
			"nodes/",
			{
				"name": node["name"],
				"label": "default",
				"plan": plan["sku"],
				"image": plan["image"],
				"ssh_keys": [ssh_key],
				"security_group_id": security_group,
				"number_of_instances": 1,
				"is_saved_image": False,
				"disable_password": True,
				"backups": False,
				"enable_bitninja": False,
				"is_ipv6_availed": False,
			},
		)
	except e2e.E2EError:
		# The request may have arrived although the reply did not. Never send it again.
		e2e._wait_until(lambda: node["name"] in _nodes_by_name(client), "E2E did not create the server", 3)


def _wait_for_node(client, node: dict):
	def running():
		entry = _nodes_by_name(client).get(node["name"])
		if not entry:
			return False
		details = {**entry, **client.request("GET", f"nodes/{entry['id']}/")}
		node["ip"], node["private_ip"] = details.get("public_ip_address"), details.get("private_ip_address")
		return (
			details.get("status") == "Running"
			and _is_ip(node["ip"])
			and _is_ip(node["private_ip"])
		)

	e2e._wait_until(running, f"{node['name']} is not running with a public and a private IP", e2e.UPGRADE_TRIES)


def _is_ip(value) -> bool:
	return bool(re.fullmatch(r"(\d{1,3}\.){3}\d{1,3}", str(value or "")))


def _insert_server(
	node: dict,
	plan: dict,
	title: str,
	team: str,
	database_server: str | None = None,
	proxy_server: str | None = None,
):
	"""The Press record. Saving it also creates the server's DNS record."""
	# Press has no plans or subscriptions for proxy servers
	plan_name = None if node["doctype"] == "Proxy Server" else e2e.save_plan(node["doctype"], plan)
	fields = {
		"doctype": node["doctype"],
		"hostname": node["hostname"],
		"title": title,
		"cluster": frappe.db.get_value("Cluster", {"cloud_provider": "Generic"}),
		"provider": "Generic",
		"team": team,
		"ip": node["ip"],
		"private_ip": node["private_ip"],
		"ssh_user": "root",
		"ssh_port": 22,
	}
	if node["doctype"] == "Proxy Server":
		domain = frappe.db.get_single_value("Press Settings", "domain")
		fields.update({"domain": domain, "domains": [{"domain": domain}], "is_primary": 1})
	else:
		fields.update({"plan": plan_name, "ram": round(plan["memory_gb"] * 1024)})
	if node["doctype"] == "Server":
		fields.update(
			{
				"database_server": database_server,
				"proxy_server": proxy_server,
				"is_standalone": 0,
				"use_for_build": 0,
				"is_self_hosted": 0,
			}
		)
	server = frappe.get_doc(fields).insert()
	frappe.db.commit()  # the DNS record exists now, so the Press record has to stay
	if plan_name and not server.subscription:  # Press usually makes it while saving
		server.create_subscription(plan_name)
	return server


def _private_ip_towards(host: str) -> str:
	"""This management server's address on the network that reaches the new server."""
	with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as connection:
		connection.connect((host, 22))  # sends nothing for UDP
		return connection.getsockname()[0]


def prepare_script(server, registry: str, management_ip: str) -> str:
	"""What E2E's Ubuntu image needs before Press's setup works on it. Safe to run again."""
	fqdn, short = shlex.quote(server.name), shlex.quote(server.hostname)
	lines = [
		"set -e",
		# E2E's one-context scripts reset the hostname at every boot
		"mkdir -p /root/one-context-disabled",
		"for f in 15-hostname net-15-hostname; do if [ -e /etc/one-context.d/$f ]; then"
		" mv /etc/one-context.d/$f /root/one-context-disabled/; fi; done",
		"if [ -d /etc/one-context.d ]; then chown -R root:root /etc/one-context.d; fi",
		f"hostnamectl set-hostname {fqdn}",
		f"grep -q {shlex.quote(' ' + server.name + ' ')} /etc/hosts || echo 127.0.1.1 {fqdn} {short} >> /etc/hosts",
		# A repository without a key on E2E images makes Press's apt step fail
		"if [ -e /etc/apt/sources.list.d/r1soft.list ]; then"
		" mv /etc/apt/sources.list.d/r1soft.list /etc/apt/sources.list.d/r1soft.list.disabled; fi",
		# E2E's sysctl.conf has a broken line, lines for a network card that is not there,
		# and turns IP forwarding off, which leaves containers without a network
		"cp -n /etc/sysctl.conf /root/sysctl.conf.before-press",
		r"sed -i 's/^Turn on/# Turn on/; s/^net\.ipv6\.conf\.ens3\./# &/' /etc/sysctl.conf",
	]
	if server.doctype == "Server":
		lines += [
			r"sed -i -E 's/^(net\.ipv4\.[a-z_.]*(ip_forward|forwarding)) *= *0/\1 = 1/' /etc/sysctl.conf",
			"sed -i 's/^vm.swappiness *=.*/vm.swappiness = 10/' /etc/sysctl.conf",
			f"grep -q {shlex.quote(' ' + registry + '$')} /etc/hosts"
			f" || echo {shlex.quote(management_ip)} {shlex.quote(registry)} >> /etc/hosts",
		]
	else:
		swappiness = 10 if server.doctype == "Proxy Server" else 1
		lines.append(f"sed -i 's/^vm.swappiness *=.*/vm.swappiness = {swappiness}/' /etc/sysctl.conf")
	lines += [
		"sysctl --system >/dev/null 2>&1 || true",
		# Ubuntu upgrades itself on first boot and holds the apt lock
		"for i in $(seq 120); do fuser /var/lib/dpkg/lock-frontend >/dev/null 2>&1 || break; sleep 5; done",
		"echo prepared",
	]
	return "\n".join(lines)


def _prepare(server):
	e2e._wait_until(
		lambda: e2e._run_on(server, "echo ssh", server.ip) == "ssh",
		f"{server.name} does not answer over SSH",
		e2e.BOOT_TRIES,
	)
	registry = frappe.db.get_single_value("Press Settings", "docker_registry_url")
	script = prepare_script(server, registry, _private_ip_towards(server.private_ip))
	if "prepared" not in e2e._run_on(server, script, server.ip):
		raise e2e.E2EError(f"Preparing {server.name} did not finish")


def _run_setup(server):
	"""Press's Setup Server, run here instead of as its own job, so the next step can follow it."""
	server.status = "Installing"
	server.save()
	frappe.db.commit()
	server._setup_server()
	server.reload()
	if server.status != "Active":
		raise e2e.E2EError(f"Press's Setup Server failed on {server.name}: see its plays in the desk")
	# Normally set by Press's own provisioning job. Without it the dashboard shows "Installing" forever.
	if server.meta.has_field("is_provisioning_press_job_completed"):
		server.db_set("is_provisioning_press_job_completed", 1)


def _patch_agent(server) -> str | None:
	"""Without this local agent patch a new bench container gets no CPU or memory limit."""
	try:
		patch = base64.b64encode(Path(AGENT_PATCH).read_bytes()).decode()
		e2e._run_on(
			server,
			"set -e; cd /home/frappe/agent/repo; "
			f"echo {patch} | base64 -d > /tmp/press-agent-limits.patch; "
			"sudo -u frappe git apply /tmp/press-agent-limits.patch; "
			"supervisorctl restart agent:worker-0 agent:worker-1",
			server.ip,
		)
	except (OSError, e2e.E2EError):
		return f"The agent patch for bench limits could not be applied on {server.name}."
	return None


def _database_is_reachable(app, db) -> bool:
	command = (
		f"timeout 5 bash -c '</dev/tcp/{db.private_ip}/3306' 2>/dev/null && echo open || echo closed"
	)
	return e2e._run_on(app, command, app.ip) == "open"


def create_server_pair(title: str, app_plan: str, db_plan: str, team: str, client: e2e.E2EClient | None = None):
	"""Background job: the E2E nodes, their Press records, and Press's setup on each."""
	state = {"status": "running", "title": title, "started": str(now_datetime()), "nodes": []}
	servers = []
	try:
		client = client or e2e.get_client()
		plans = check_plans(app_plan, db_plan, client)
		proxy_name = active_proxy()
		roles = _roles()
		hostnames = next_hostnames()
		slug = re.sub(r"[^a-z0-9]+", "-", title.lower()).strip("-")
		ssh_key = Path(SSH_PUBLIC_KEY).read_text().strip()
		groups = [g for g in client.request("GET", "security_group/") if g.get("is_default")]
		if not groups:
			raise e2e.E2EError("E2E has no default security group")

		nodes = [
			{"doctype": doctype, "hostname": hostnames[doctype], "name": f"{hostnames[doctype]}-{slug}", "role": role}
			for doctype, _letter, role in roles
		]
		for node in nodes:
			_create_node(client, state, node, plans[node["doctype"]], ssh_key, groups[0]["id"])
		_step(state, "Waiting for E2E to start the servers")
		for node in nodes:
			_wait_for_node(client, node)

		_step(state, "Creating the Press records and DNS records")
		for node in nodes:  # the app server comes last: it links to the other two
			links = {}
			if node["doctype"] == "Server":
				links = {"database_server": servers[0].name, "proxy_server": proxy_name or servers[1].name}
			servers.append(
				_insert_server(node, plans[node["doctype"]], f"{title} - {node['role']}", team, **links)
			)
			frappe.db.commit()
		db, app = servers[0], servers[-1]
		proxy = servers[1] if len(servers) == 3 else None

		for server in servers:
			_step(state, f"Preparing {server.name}")
			_prepare(server)
		_step(state, f"Setting up {db.name} (database server)")
		_run_setup(db)
		_step(state, f"Upgrading MariaDB on {db.name}")
		db._upgrade_mariadb(throw_on_failure=True)
		if proxy:
			_step(state, f"Setting up {proxy.name} (proxy server)")
			_run_setup(proxy)
			proxy.setup_wildcard_hosts()
		_step(state, f"Setting up {app.name} (application server)")
		_run_setup(app)
		_step(state, f"Adding {app.name} to the proxy")
		app.add_upstream_to_proxy()

		notes = [note for note in [_patch_agent(app)] if note]
		if not _database_is_reachable(app, db):
			notes.append(
				f"In the E2E console, allow TCP 3306 from {app.private_ip} on {db.name}: "
				"sites cannot be created before that."
			)
		if proxy:
			notes.append(
				f"Add the DNS record *.{proxy.domain} as a CNAME to {proxy.name}: without it, Press's cleanup"
				" job leaves sites with no DNS."
			)
		notes.append(
			f"Restrict the registry in nginx on the management server to 127.0.0.1, itself and {app.private_ip}."
		)
		notes.append(
			"Still to do by hand: accidental protection in the E2E console, swap, MariaDB and bench "
			"tuning, Use For Build and the Build Server setting, and adding the servers to monitoring."
		)
		state.update({"status": "done", "step": "Done", "notes": notes, "finished": str(now_datetime())})
		app.add_comment("Info", f"Created on E2E with {db.name}. " + " ".join(notes))
		_step(state, "Done")
	except Exception as e:
		frappe.db.rollback()
		created = ", ".join(node["name"] for node in state["nodes"])
		error = str(e)
		if created:
			error += f" Servers on E2E that may exist and are billed: {created}."
		state.update({"status": "failed", "error": error, "finished": str(now_datetime())})
		for node in state["nodes"]:  # the records that exist, however far this got
			name = frappe.db.get_value(node["doctype"], {"hostname": node["hostname"]})
			if not name:
				continue
			server = frappe.get_doc(node["doctype"], name)
			if server.status != "Active":
				frappe.db.set_value(server.doctype, server.name, "status", "Broken")
			server.add_comment("Info", f"E2E server creation failed: {error}")
		_set_json("e2e_new_server_state", state)
		log_error("E2E New Server Error", server_title=title)
		frappe.db.commit()
		raise
