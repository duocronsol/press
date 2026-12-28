"""Connection limit for each site's MariaDB user. Local Duocron change.

Each site's database user gets MAX_USER_CONNECTIONS from its Site Plan, so one site cannot take all
connections of a shared database server. There is no per-user MAX_STATEMENT_TIME: it also stops
ALTER TABLE during migrate. Query time is limited by Frappe instead (see limits.common_site_config).
"""

from __future__ import annotations

import json
import re

import frappe
from frappe.utils import cint

from press.press.doctype.release_group import limits
from press.runner import Ansible
from press.utils import log_error

DEFAULT_CONNECTIONS = 10
# these jobs create the database user again, without a limit
JOB_TYPES = ("New Site", "New Site from Backup", "Restore Site", "Reinstall Site")


def connection_limit(team: str, plan: str | None) -> int:
	"""0 is no limit: sites of operator teams."""
	if limits.is_operator_team(team):
		return 0
	value = 0
	if plan and frappe.get_meta("Site Plan").has_field("database_connections"):
		value = cint(frappe.db.get_value("Site Plan", plan, "database_connections"))
	return value or DEFAULT_CONNECTIONS


def _database_name(site) -> str | None:
	"""Ask the agent: Site.database_name is empty after a restore and stale after a site migration."""
	try:
		info = frappe.get_doc("Site", site.name).fetch_info(database_only=True)
		name = info.get("config", {}).get("db_name")
	except Exception:
		name = None
	name = name or site.database_name
	return name if name and re.fullmatch(r"\w+", name) else None


def apply(database_server: str, site_name: str | None = None):
	"""Set the limit of every site on this database server, or of one of them."""
	servers = frappe.get_all("Server", {"database_server": database_server}, pluck="name")
	filters = {"server": ("in", servers), "status": ("not in", ("Pending", "Archived"))}
	if site_name:
		filters["name"] = site_name
	rows, unknown = [], []
	for site in frappe.get_all("Site", filters, ["name", "team", "plan", "database_name"]):
		if database := _database_name(site):
			rows.append({"database": database, "connections": connection_limit(site.team, site.plan)})
		else:
			unknown.append(site.name)
	if unknown:
		log_error("Database Limit: database name unknown", sites=unknown)
	if not rows:
		return

	server = frappe.get_doc("Database Server", database_server)
	try:
		play = Ansible(
			playbook="database_user_limits.yml",
			server=server,
			user=server._ssh_user(),
			port=server._ssh_port(),
			variables={
				"mariadb_root_password": server.get_password("mariadb_root_password"),
				"site_limits": json.dumps(rows),
			},
		).run()
		if play.status != "Success":
			log_error("Database Limit: play failed", database_server=database_server, play=play.name)
	except Exception:
		log_error("Database Limit: could not run", database_server=database_server)


def apply_for_site(site_name: str):
	server = frappe.db.get_value("Site", site_name, "server")
	if database_server := frappe.db.get_value("Server", server, "database_server"):
		apply(database_server, site_name)


def enqueue_for_site(site_name: str):
	frappe.enqueue(
		"press.press.doctype.database_server.database_limits.apply_for_site",
		queue="long",
		site_name=site_name,
		enqueue_after_commit=True,
	)


def on_job_update(job):
	if job.status == "Success" and job.job_type in JOB_TYPES and job.site:
		enqueue_for_site(job.site)


def apply_all():
	"""Hourly: catches whatever the events above missed, such as a plan or team that changed."""
	for database_server in frappe.get_all(
		"Database Server", {"status": "Active", "is_primary": 1}, pluck="name"
	):
		frappe.enqueue(
			"press.press.doctype.database_server.database_limits.apply",
			queue="long",
			database_server=database_server,
			job_id=f"database_limits:{database_server}",
			deduplicate=True,
		)
