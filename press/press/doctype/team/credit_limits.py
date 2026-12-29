"""Prepaid customers are held to their credit. Local Duocron change.

Press takes a month's usage from the credit only when it makes the invoice, so a customer whose credit
is used up keeps running for weeks. This counts the open invoices too, warns, and suspends the sites.

Run once after adding it: bench --site <site> execute press.press.doctype.team.credit_limits.create_fields
"""

from __future__ import annotations

import frappe
from frappe import _
from frappe.utils import add_days, flt, fmt_money, getdate, today

from press.press.doctype.communication_info.communication_info import get_communication_info
from press.press.doctype.release_group import limits
from press.utils import log_error

WARN_DAYS = 7  # warn when less than this many days of charges are left
GRACE_DAYS = 3  # suspend this many days after the credit is used up
OPEN_INVOICE = ("Draft", "Invoice Created", "Unpaid")
REASON = "Prepaid credit used up"


def is_prepaid_customer(team) -> bool:
	return bool(
		team.enabled
		and not team.free_account
		and not team.parent_team
		and not team.billing_team
		and team.payment_mode == "Prepaid Credits"
		and not limits.is_operator_team(team.name)
	)


def unused_credit(team) -> float:
	"""Credit that is left after the usage that is not yet taken from it."""
	owed = frappe.get_all(
		"Invoice",
		{"team": team.name, "type": "Subscription", "status": ("in", OPEN_INVOICE), "docstatus": ("<", 2)},
		pluck="amount_due",
	)
	return flt(flt(team.get_balance()) - sum(flt(amount) for amount in owed), 2)


def _price_field(team) -> str:
	return "price_inr" if team.currency == "INR" else "price_usd"


def monthly_charge(team) -> float:
	rows = frappe.get_all(
		"Subscription",
		{"team": team.name, "enabled": 1, "plan_type": ("in", ("Site Plan", "Server Plan"))},
		["plan_type", "plan"],
	)
	return sum(flt(frappe.db.get_value(row.plan_type, row.plan, _price_field(team))) for row in rows)


def own_bench_price(team) -> float:
	"""Monthly price of the cheapest Site Plan that includes an own bench."""
	field = _price_field(team)
	prices = frappe.get_all(
		"Site Plan",
		{"enabled": 1, "document_type": "Site", "private_benches": 1, "dedicated_server_plan": 0, field: (">", 0)},
		pluck=field,
		order_by=f"{field} asc",
		limit=1,
	)
	return flt(prices[0]) if prices else 0


def require_credit_for_own_bench(team_name: str):
	"""A bench costs nothing by itself, so it needs credit for the plan that pays for it."""
	team = frappe.get_doc("Team", team_name)
	if team.free_account or team.parent_team or team.billing_team:
		return
	needed = own_bench_price(team)
	if needed and unused_credit(team) < needed:
		frappe.throw(
			_("An own bench needs at least {0} of unused credit. Please add credit first.").format(
				fmt_money(needed, currency=team.currency)
			)
		)


# Daily check


def _has_fields() -> bool:
	return frappe.get_meta("Team").has_field("credit_suspended_sites")


def enforce_credit():
	"""Daily: warn, suspend and restore prepaid customers."""
	if not _has_fields():
		return
	filters = {"enabled": 1, "free_account": 0, "payment_mode": "Prepaid Credits"}
	for name in frappe.get_all("Team", filters, pluck="name"):
		enforce_one(name)


def enforce_one(team: str):
	try:
		enforce_team(team)
		frappe.db.commit()
	except Exception:
		frappe.db.rollback()
		log_error("Prepaid Credit Check Error", team=team)


def on_credit_change(doc, method=None):
	"""Balance Transaction submitted: restore the sites as soon as credit is added."""
	if doc.type == "Adjustment" and flt(doc.amount) > 0 and _has_fields():
		frappe.enqueue(
			"press.press.doctype.team.credit_limits.enforce_one", team=doc.team, enqueue_after_commit=True
		)


def enforce_team(name: str):
	team = frappe.get_doc("Team", name)
	if not is_prepaid_customer(team):
		return
	credit = unused_credit(team)
	if credit > 0:
		restore(team)
		low = credit < monthly_charge(team) / 30 * WARN_DAYS
		values = {"credit_empty_since": None}
		if not low:
			values["credit_warned_on"] = None
		elif not team.credit_warned_on:
			warn(team, "low", credit)
			values["credit_warned_on"] = today()
		frappe.db.set_value("Team", name, values)
		return

	sites = frappe.get_all(
		"Site", {"team": name, "free": 0, "status": ("in", ("Active", "Inactive", "Broken"))}, pluck="name"
	)
	if not sites:
		return
	if not team.credit_empty_since:
		warn(team, "empty", credit)
		frappe.db.set_value("Team", name, {"credit_empty_since": today(), "credit_warned_on": today()})
	elif getdate(team.credit_empty_since) <= getdate(add_days(today(), -GRACE_DAYS)):
		suspend(team, sites)


def _suspended_by_credit(team) -> set[str]:
	return set((team.credit_suspended_sites or "").split())


def _record_suspended(team, sites: set[str]):
	team.credit_suspended_sites = "\n".join(sorted(sites))
	frappe.db.set_value("Team", team.name, "credit_suspended_sites", team.credit_suspended_sites)


def suspend(team, sites: list[str]):
	done = _suspended_by_credit(team)
	new = []
	for site_name in sites:
		try:
			frappe.get_doc("Site", site_name).suspend(REASON)
			done.add(site_name)
			new.append(site_name)
			_record_suspended(team, done)
			frappe.db.commit()
		except Exception:
			frappe.db.rollback()
			log_error("Prepaid Credit Suspension Error", site=site_name)
	if new:
		warn(team, "suspended", unused_credit(team))


def restore(team):
	"""Unsuspend only what this check suspended."""
	sites = _suspended_by_credit(team)
	for site_name in sorted(sites):
		try:
			site = frappe.get_doc("Site", site_name)
			# a site over its storage limit stays suspended
			if site.status == "Suspended" and not site.site_usage_exceeded:
				site.unsuspend("Credit added")
			_record_suspended(team, _suspended_by_credit(team) - {site_name})
			frappe.db.commit()
		except Exception:
			frappe.db.rollback()
			log_error("Prepaid Credit Restore Error", site=site_name)


def warn(team, stage: str, credit: float):
	amount = fmt_money(credit, currency=team.currency)
	subject, message = {
		"low": (
			"Your credit is running low",
			f"Your unused credit is {amount}, less than {WARN_DAYS} days of charges. Please add credit.",
		),
		"empty": (
			"Your credit is used up",
			f"Your unused credit is {amount}. Your sites will be suspended in {GRACE_DAYS} days unless you add credit.",
		),
		"suspended": (
			"Your sites are suspended",
			"Your sites were suspended because your credit is used up. They come back when you add credit.",
		),
	}[stage]
	try:
		recipients = get_communication_info("Email", "Billing", "Team", team.name) or [team.user]
		frappe.sendmail(recipients=recipients, subject=subject, message=message)
	except Exception:
		log_error("Prepaid Credit Warning Not Sent", team=team.name, stage=stage)


# Fields


def create_fields():
	from frappe.custom.doctype.custom_field.custom_field import create_custom_fields

	def field(fieldname, label, fieldtype, after):
		return {
			"fieldname": fieldname,
			"label": label,
			"fieldtype": fieldtype,
			"insert_after": after,
			"read_only": 1,
			"no_copy": 1,
		}

	create_custom_fields(
		{
			"Team": [
				field("credit_empty_since", "Credit Used Up Since", "Date", "max_private_benches"),
				field("credit_warned_on", "Credit Warning Sent On", "Date", "credit_empty_since"),
				field("credit_suspended_sites", "Sites Suspended for Credit", "Small Text", "credit_warned_on"),
			]
		},
		ignore_validate=True,
	)
