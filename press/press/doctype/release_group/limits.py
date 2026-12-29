"""RAM and CPU caps, private bench count and approved apps for customer benches. Local Duocron change.

A customer team is any team whose owner is not a System Manager. The limits live in custom fields
that the dashboard cannot write (see create_fields).
"""

from __future__ import annotations

import frappe
from frappe import _
from frappe.utils import cint

# memory MB, vCPU
SHARED_CAP = (4096, 4)  # a public bench, shared by many customers
PRIVATE_CAP = (2048, 2)
RESERVED_MB = 3072  # kept free on every app server for builds and the system
MAX_PRIVATE_BENCHES = 1
LIVE_BENCH = ("Pending", "Installing", "Updating", "Active")


def _has(doctype: str, field: str) -> bool:
	return frappe.get_meta(doctype).has_field(field)


def is_operator_team(team: str | None) -> bool:
	user = team and frappe.db.get_value("Team", team, "user")
	return bool(user) and (user == "Administrator" or "System Manager" in frappe.get_roles(user))


def is_operator_session() -> bool:
	return frappe.session.user == "Administrator" or "System Manager" in frappe.get_roles()


def protect(doc, *fields: str):
	"""Only operators may set or change these fields."""
	if is_operator_session():
		return
	before = doc.get_doc_before_save()
	for field in fields:
		old = before.get(field) if before else None
		if (doc.get(field) or 0) != (old or 0):
			frappe.throw(_("You cannot change this limit"), frappe.PermissionError)


# Caps


def get_cap(group: str) -> tuple[int, int]:
	"""(memory MB, vCPU) of each bench of this group."""
	fields = ["public"] + [f for f in ("cap_memory_mb", "cap_vcpu") if _has("Release Group", f)]
	values = frappe.db.get_value("Release Group", group, fields, as_dict=True) or frappe._dict()
	memory, vcpu = SHARED_CAP if values.public else PRIVATE_CAP
	return cint(values.cap_memory_mb) or memory, cint(values.cap_vcpu) or vcpu


def bench_config(group: str) -> dict:
	"""Keys that overwrite whatever else a bench's config says."""
	memory, vcpu = get_cap(group)
	return {
		"memory_high": memory * 3 // 4,
		"memory_max": memory,
		"memory_swap": memory + 1024,
		"vcpu": vcpu,
		"gunicorn_workers": max(2, memory // 1024),
		"background_workers": max(1, memory // 2048),
	}


def common_site_config(group: str) -> dict:
	"""Keys forced on benches that hold customer sites."""
	public, team = frappe.db.get_value("Release Group", group, ["public", "team"])
	if not public and is_operator_team(team):
		return {}
	# Frappe then stops a query after 1.5 x the request or background job timeout
	return {"enable_db_statement_timeout": 1}


# Server capacity


def check_server_ram(group: str, servers: list[str]):
	"""Refuse a bench that would commit more RAM than the server has, less the reserve.

	Each bench group counts once per server: old and new benches of one deploy overlap.
	"""
	reserved = RESERVED_MB
	if _has("Press Settings", "bench_reserved_memory_mb"):
		reserved = cint(frappe.db.get_single_value("Press Settings", "bench_reserved_memory_mb")) or reserved
	needed = get_cap(group)[0]
	for server in servers:
		# the lock makes two deploys at the same time wait for each other
		ram = cint(frappe.db.get_value("Server", server, "ram", for_update=True))
		others = set(
			frappe.get_all("Bench", {"server": server, "status": ("in", LIVE_BENCH)}, pluck="group")
		) - {group}
		committed = sum(get_cap(other)[0] for other in others)
		if ram and committed + needed <= ram - reserved:
			continue
		if not is_operator_session():
			frappe.throw(_("There is no free capacity for this bench right now. Please contact us."))
		if not ram:
			frappe.throw(_("The RAM of {0} is not recorded, so bench capacity cannot be checked").format(server))
		frappe.throw(
			_("{0} is full: {1} MB committed + {2} MB for this bench is more than {3} MB ({4} MB RAM less {5} MB)").format(
				server, committed, needed, ram - reserved, ram, reserved
			)
		)


# Private benches per team


def max_private_benches(team: str) -> int:
	if _has("Team", "max_private_benches"):
		if limit := cint(frappe.db.get_value("Team", team, "max_private_benches")):
			return limit
	if _has("Press Settings", "customer_max_private_benches"):
		if limit := cint(frappe.db.get_single_value("Press Settings", "customer_max_private_benches")):
			return limit
	return MAX_PRIVATE_BENCHES


def check_private_bench_count(group):
	if group.public or not group.enabled or is_operator_team(group.team):
		return
	before = group.get_doc_before_save()
	if before and before.team == group.team and before.enabled and not before.public:
		return  # already counted
	frappe.db.get_value("Team", group.team, "name", for_update=True)
	count = frappe.db.count(
		"Release Group", {"team": group.team, "public": 0, "enabled": 1, "name": ("!=", group.name or "")}
	)
	limit = max_private_benches(group.team)
	if count >= limit:
		frappe.throw(_("Your account can have {0} private bench(es). Please contact us for more.").format(limit))

	from press.press.doctype.team.credit_limits import require_credit_for_own_bench  # it imports this module

	require_credit_for_own_bench(group.team)


# Plans for own benches


def check_plan_for_bench(team: str, group: str | None, plan: str | None):
	"""A customer's site on their own bench needs a plan that includes one."""
	if is_operator_session() or is_operator_team(team) or not (group and plan):
		return
	if frappe.db.get_value("Release Group", group, "public"):
		return
	values = frappe.db.get_value("Site Plan", plan, ["private_benches", "dedicated_server_plan"], as_dict=True)
	if values and (values.private_benches or values.dedicated_server_plan):
		return
	frappe.throw(_("A site on your own bench needs a plan that includes one. Please choose a bigger plan."))


# Approved apps


def is_approved(source: str) -> bool:
	return _has("App Source", "approved_for_customers") and bool(
		frappe.db.get_value("App Source", source, "approved_for_customers")
	)


def _refuse_unapproved(sources):
	for source in sources:
		if not is_approved(source):
			title = frappe.db.get_value("App Source", source, "app") or source
			frappe.throw(_("The app {0} is not approved yet. Please contact us.").format(title))


def check_group_apps(group):
	"""Sources being added to a customer's bench group."""
	if is_operator_team(group.team):
		return
	before = group.get_doc_before_save()
	kept = {row.source for row in before.apps} if before and before.team == group.team else set()
	_refuse_unapproved([row.source for row in group.apps if row.source not in kept])


def check_candidate(candidate):
	"""Every deploy starts with a Deploy Candidate: check its apps and the servers' capacity."""
	group = frappe.get_doc("Release Group", candidate.group)
	if not is_operator_team(group.team):
		_refuse_unapproved([row.source for row in candidate.apps])
		for row in candidate.apps:
			if row.release and frappe.db.get_value("App Release", row.release, "source") != row.source:
				frappe.throw(_("A release does not belong to its app source"))
	check_server_ram(group.name, [row.server for row in group.servers])


def can_give_app(team: str, source: str) -> bool:
	"""A shared bench also carries apps that are not for every customer, such as another client's own app."""
	if is_operator_session() or is_operator_team(team):
		return True
	return is_approved(source) or frappe.db.get_value("App Source", source, "team") == team


def check_site_apps(team: str, bench: str, apps: list[str]):
	"""Apps about to be added to a site."""
	sources = dict(frappe.get_all("Bench App", {"parent": bench}, ["app", "source"], as_list=True))
	for app in apps:
		if app in sources and not can_give_app(team, sources[app]):
			frappe.throw(_("The app {0} is not approved yet. Please contact us.").format(app))


# Fields


def create_fields():
	"""Run once: bench --site <site> execute press.press.doctype.release_group.limits.create_fields"""
	from frappe.custom.doctype.custom_field.custom_field import create_custom_fields

	def field(fieldname, label, fieldtype, after, description):
		return {
			"fieldname": fieldname,
			"label": label,
			"fieldtype": fieldtype,
			"insert_after": after,
			"description": description,
			"no_copy": 1,
		}

	create_custom_fields(
		{
			"Release Group": [
				field("cap_memory_mb", "Bench RAM Cap (MB)", "Int", "title", "0 = default (shared 4096, private 2048)"),
				field("cap_vcpu", "Bench vCPU Cap", "Int", "cap_memory_mb", "0 = default (shared 4, private 2)"),
			],
			"Team": [
				field("max_private_benches", "Max Private Benches", "Int", "user", "0 = default from Press Settings"),
			],
			"App Source": [
				field("approved_for_customers", "Approved for Customers", "Check", "app", "Customer benches may use it"),
			],
			"Press Settings": [
				field("customer_max_private_benches", "Private Benches per Customer", "Int", "domain", "0 = 1"),
				field("bench_reserved_memory_mb", "RAM Kept Free for Builds (MB)", "Int", "customer_max_private_benches", "0 = 3072"),
			],
		},
		# Press Settings JSON repeats one fieldname, which fails Frappe's field validation
		ignore_validate=True,
	)
	create_custom_fields(
		{
			"Site Plan": [
				field("database_connections", "Database Connections", "Int", "database_access", "0 = 10"),
			],
		},
		ignore_validate=True,
	)
	# a customer's site config must not switch the query time limit off
	if not frappe.db.exists("Site Config Key Blacklist", "enable_db_statement_timeout"):
		frappe.get_doc({"doctype": "Site Config Key Blacklist", "key": "enable_db_statement_timeout"}).insert()
