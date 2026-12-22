"""Home role resolution and read gating, without a Frappe site.

FakeSite keeps records in memory and answers both kinds of read the way Frappe does: get_all,
db.count and a bare qb.get_query are elevated, while get_list and get_query(ignore_permissions=False)
apply DocPerms, record rules and permlevels. A figure that skips the permission check therefore
shows up in the payload here exactly as it would on a site."""

import json
import operator
import sys
import unittest
from datetime import date, datetime, timedelta
from importlib.util import module_from_spec, spec_from_file_location
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

USER = "user@example.com"
V2_ROLE = "Site Portfolio Role"
TODAY = "2026-08-21"
YESTERDAY = "2026-08-20"
MINE, OTHERS = "PRJ-MINE", "PRJ-OTHERS"

# Figures no other record produces, so a leak is recognisable anywhere in the payload.
BOQ_AMOUNT, COST_AMOUNT = 7100001.0, 7200002.0
SCO_IMPACT = 7300003.0
RECEIVABLE, PAYABLE = 7400004.0, 7500005.0
ON_ORDER, BANK_BALANCE = 7600006.0, 7700007.0
CLIENT, CLIENT_NAME = "CUST-SECRET", "Secret Client Ltd"

# The tiles and alerts each role gets when it can read everything behind them.
FULL_HOME = {
	"admin": (
		["Active projects", "Open tasks", "Users", "Pending stage approvals"],
		["stages", "sco", "overdue"],
	),
	"bsa": (
		["Active projects", "Open tasks", "Users", "Pending stage approvals"],
		["stages", "sco", "overdue"],
	),
	"director": (
		["Active projects", "Projects at risk", "Receivables", "Payables"],
		["stages", "sco", "recv"],
	),
	"pm": (
		["Active projects", "Open tasks", "Stage approvals", "MRs awaiting approval"],
		["stages", "mrs", "overdue-del"],
	),
	"accountant": (
		["Cash & bank", "Receivables", "Payables", "Expenses to verify"],
		["exp", "petty", "recv"],
	),
	"estimator": (
		["Draft BOQs", "Approved BOQs", "Estimate templates", "Assemblies"],
		["drafts", "templates", "assemblies"],
	),
	"qs": (["Draft BOQs", "Approved BOQs", "MBs to certify", "Active projects"], ["mbs", "drafts", "sco"]),
	"procurement": (
		["MRs to approve", "Received this week", "On order", "Overdue deliveries"],
		["overdue-del", "mrs", "on-order"],
	),
	"store-keeper": (
		["Deliveries open", "Received this week", "Overdue deliveries", "Active projects"],
		["overdue-del", "open-del", "received"],
	),
	"foreman": (
		["Attendance today", "My open tasks", "Overdue", "Progress today"],
		["att", "overdue", "progress"],
	),
	"hr-manager": (
		["Active workers", "Attendance this week", "Overtime (hrs) this week", "Active projects"],
		["att-week", "ot", "workers"],
	),
	"site-engineer": (
		["My open tasks", "Due this week", "Overdue", "Progress today"],
		["overdue", "deliveries", "progress"],
	),
}


class Row(dict):
	__getattr__ = dict.get


class Refused(Exception):
	"""frappe.PermissionError"""


def load_module(name, path):
	spec = spec_from_file_location(name, Path(__file__).resolve().parents[1] / path)
	module = module_from_spec(spec)
	sys.modules[name] = module
	spec.loader.exec_module(module)
	return module


def _day(value):
	return value if isinstance(value, date) else datetime.strptime(str(value), "%Y-%m-%d").date()


def _matches(value, condition):
	op, want = condition if isinstance(condition, (list, tuple)) else ("=", condition)
	if op == "in":
		return value in want or (value is None and "" in want)
	if op == "not in":
		return value not in want
	if op == "is":
		return bool(value) == (want == "set")
	if op == "like":
		return want.strip("%") in str(value or "")
	if op == "between":
		return value is not None and want[0] <= value <= want[1]
	compare = {"=": operator.eq, "<": operator.lt, ">": operator.gt, ">=": operator.ge}[op]
	return value is not None and compare(value, want)


def _records():
	"""One record of each kind in the caller's project and one in a project they aren't on."""
	docs = {
		"Project": [
			Row(
				name=name,
				project_name=f"Tower {name}",
				company="ACME",
				customer=CLIENT,
				status="Open",
				project_status="Ongoing",
				percent_complete=10,
				expected_start_date="2026-01-01",
				expected_end_date="2026-12-31",
				estimated_costing=COST_AMOUNT,
			)
			for name in (MINE, OTHERS)
		],
		"Customer": [Row(name=CLIENT, customer_name=CLIENT_NAME)],
		"User": [Row(name=USER, enabled=1, persona="P")],
		"Employee": [Row(name="EMP-1", status="Active")],
		"Estimate Template": [Row(name="ET-1")],
		"Assembly": [Row(name="ASM-1")],
		"Account": [Row(name="Bank - A", company="ACME", is_group=0, account_type="Bank")],
		"GL Entry": [Row(name="GL-1", account="Bank - A", posting_date=YESTERDAY, balance=BANK_BALANCE)],
	}
	per_project = {
		"BOQ": dict(status="Approved", planned_amount=BOQ_AMOUNT),
		"Task": dict(
			subject="Pour slab",
			status="Working",
			progress=40,
			exp_end_date=YESTERDAY,
			_assign=json.dumps([USER]),
		),
		"Task Progress Entry": dict(entry_date=TODAY),
		"Stage Planning": dict(workflow_state="Pending Approval"),
		"Scope Change Order": dict(title="Extra floor", status="Pending Approval", impact=SCO_IMPACT),
		"Sales Invoice": dict(docstatus=1, outstanding_amount=RECEIVABLE, due_date=YESTERDAY),
		"Purchase Invoice": dict(docstatus=1, outstanding_amount=PAYABLE),
		"Purchase Order": dict(
			docstatus=1, status="To Receive", per_received=0, schedule_date=YESTERDAY, grand_total=ON_ORDER
		),
		"Material Request": dict(docstatus=0),
		"Purchase Receipt": dict(docstatus=1, posting_date=TODAY),
		"Measurement Book": dict(status="Draft"),
		"Expense Entry": dict(docstatus=0),
		"Petty Cash Request": dict(status="Requested"),
		"Field Attendance": dict(docstatus=1, date=TODAY),
		"Overtime Attendance Register": dict(overtime_hours=3),
	}
	for doctype, fields in per_project.items():
		docs[doctype] = [
			Row(name=f"{doctype}-{project}", project=project, company="ACME", owner=owner, **fields)
			for project, owner in ((MINE, USER), (OTHERS, "someone@example.com"))
		]
	return docs


class FakeSite:
	def __init__(self):
		self.docs = _records()
		self.read = set(self.docs)  # doctypes the caller holds read on
		self.select = set()  # doctypes the caller may only pick in a link field
		self.shared = {}  # doctype -> names shared with a caller who has no DocPerm
		self.rules = {}  # doctype -> record filter (if_owner, User Permission, query condition)
		self.permlevels = {}  # (doctype, field) -> a level the caller does not hold
		self.balance_reads = []
		self.queries = []  # (doctype, filters) of every read that reached the database
		self.form_dict = {}  # request parameters

	# --- permission model ---
	def has_permission(self, doctype, ptype="read", *args, **kwargs):
		if doctype not in self.docs:
			raise LookupError(f"DocType {doctype} not found")
		granted = self.read | self.select if ptype == "select" else self.read
		return doctype in granted or bool(self.shared.get(doctype))

	def _visible(self, doctype):
		if not self.has_permission(doctype, "select"):  # as in Frappe, a query accepts select or read
			raise Refused(doctype)
		if doctype not in self.read | self.select:
			return [d for d in self.docs[doctype] if d.name in self.shared[doctype]]
		return [d for d in self.docs[doctype] if self.rules.get(doctype, lambda d: True)(d)]

	def _select(self, doctype, filters, elevated):
		self.queries.append((doctype, filters or {}))
		if doctype not in self.docs:
			raise LookupError(doctype)
		if not elevated:
			for field in filters or {}:
				if (doctype, field) in self.permlevels:
					raise Refused(field)
		rows = self.docs[doctype] if elevated else self._visible(doctype)
		return [d for d in rows if all(_matches(d.get(f), c) for f, c in (filters or {}).items())]

	def _list(
		self, doctype, elevated, filters=None, fields=None, pluck=None, limit=None, as_list=False, **kwargs
	):
		fields = [pluck] if pluck else fields or ["name"]
		if not elevated:
			fields = [f for f in fields if (doctype, f) not in self.permlevels]
		rows = [Row({f: d.get(f) for f in fields}) for d in self._select(doctype, filters, elevated)]
		rows = rows[: limit or None]
		if pluck:
			return [r[pluck] for r in rows]
		return [tuple(r.values()) for r in rows] if as_list else rows

	def _get_query(self, doctype, filters=None, fields=None, ignore_permissions=True, **kwargs):
		spec = (fields if isinstance(fields, (list, tuple)) else [fields])[0]
		func = "SUM" if "SUM" in spec else "COUNT"
		if not ignore_permissions and (doctype, spec[func]) in self.permlevels:
			raise Refused(spec[func])
		rows = self._select(doctype, filters, ignore_permissions)
		value = len(rows)
		if func == "SUM":
			value = sum(d.get(spec["SUM"]) or 0 for d in rows) if rows else None
		return SimpleNamespace(run=lambda **kw: [Row({spec["as"]: value})])

	def _get_meta(self, doctype):
		if doctype not in self.docs:
			raise LookupError(doctype)

		def permitted(*args, **kwargs):
			fields = {f for d in self.docs[doctype] for f in d}
			return (
				[f for f in fields if (doctype, f) not in self.permlevels]
				if self.has_permission(doctype)
				else []
			)

		return SimpleNamespace(
			get_permitted_fieldnames=permitted,
			get_permlevel_access=lambda *a, **k: [0] if doctype in self.read else [],
			get_field=lambda f: SimpleNamespace(permlevel=2 if (doctype, f) in self.permlevels else 0),
		)

	def _get_balance_on(
		self, account, date=None, in_account_currency=True, apply_gl_entry_permissions=False, **kwargs
	):
		self.balance_reads.append(account)
		date = date or self.form_dict.get("date")  # ERPNext falls back to the request, then to no limit
		rows = self._visible("GL Entry") if apply_gl_entry_permissions else self.docs["GL Entry"]
		rows = [d for d in rows if d.account == account and (not date or d.posting_date <= str(date))]
		return sum(d.balance if in_account_currency else d.get("company_balance", d.balance) for d in rows)

	# --- frappe ---
	def modules(self, user, conf, roles, persona):
		def throw(message, exc):
			raise exc(message)

		class Sum:
			def __init__(self, field):
				self.field = field

			def as_(self, alias):
				return {"SUM": self.field, "as": alias}

		class Table:
			def __getitem__(self, field):
				return field

		def get_value(doctype, name, field, as_dict=False):
			if doctype == "User":
				return persona and persona.name
			return persona if as_dict else persona and persona.get(field)

		# Reads only: a Persona, User or role write has nothing to call and fails the test.
		frappe = SimpleNamespace(
			conf=conf,
			session=SimpleNamespace(user=user),
			PermissionError=Refused,
			throw=throw,
			get_roles=lambda user=None: list(roles),
			has_permission=self.has_permission,
			get_meta=self._get_meta,
			get_list=lambda doctype, **kw: self._list(doctype, False, **kw),
			get_all=lambda doctype, **kw: self._list(doctype, True, **kw),
			db=SimpleNamespace(
				get_value=get_value,
				exists=lambda doctype, name, **kw: name if name in self.docs else None,
				count=lambda doctype, filters=None: len(self._select(doctype, filters, True)),
			),
			qb=SimpleNamespace(DocType=lambda doctype: Table(), get_query=self._get_query),
			whitelist=lambda *args, **kwargs: lambda fn: fn,
			_dict=Row,
			_=lambda msg, args=(): msg.format(*args),
		)
		return {
			"frappe": frappe,
			"frappe.utils": SimpleNamespace(
				add_days=lambda d, n: _day(d) + timedelta(days=n),
				date_diff=lambda a, b: (_day(a) - _day(b)).days,
				flt=lambda v: float(v or 0),
				getdate=_day,
				nowdate=lambda: TODAY,
			),
			"frappe.query_builder.functions": SimpleNamespace(Sum=Sum),
			"erpnext.accounts.utils": SimpleNamespace(get_balance_on=self._get_balance_on),
			"buildsuite_core.utils.project": SimpleNamespace(default_company=lambda: "ACME"),
			"buildsuite_core.permissions.resource_map": SimpleNamespace(RESOURCE_DOCTYPES={}),
			"buildsuite_core.permissions.setup": SimpleNamespace(BUILDSUITE_ROLES=()),
		}


class HomeCase(unittest.TestCase):
	user = USER
	persona = None

	def setUp(self):
		self.site = FakeSite()
		self.conf = Row()
		self.roles = [V2_ROLE]

	def use_persona(self, slug, enabled=1):
		self.persona = Row(name="P", slug=slug, enabled=enabled)

	def call_home(self, function, *args):
		modules = self.site.modules(self.user, self.conf, self.roles, self.persona)
		with patch.dict(sys.modules, modules):
			load_module("buildsuite_core.api.permission", "api/permission.py")
			return getattr(load_module("buildsuite_core.api.home", "api/home.py"), function)(*args)

	def role(self):
		return self.call_home("_resolve_role", self.user)

	def dashboard(self):
		return self.call_home("get_home_dashboard")

	def shown(self, dash):
		return [t["label"] for t in dash["snapshot"]], [a["key"] for a in dash["alerts"]]

	def tile(self, dash, label):
		return next(t["value"] for t in dash["snapshot"] if t["label"] == label)

	def assertNowhere(self, dash, *secrets):
		payload = json.dumps(dash)
		for secret in secrets:
			# A leaked total may cover one project's record or both.
			for value in (secret, secret * 2) if isinstance(secret, float) else (secret,):
				self.assertNotIn(str(value), payload)


class TestHomeRole(HomeCase):
	def map_role(self, slug):
		self.conf.update(buildsuite_allowed_roles=[V2_ROLE], buildsuite_role_persona_slug_map={V2_ROLE: slug})

	def test_site_map_supplies_the_role_when_no_persona_is_set(self):
		for slug in ("director", "qs", "pm", "procurement", "store-keeper"):
			with self.subTest(slug=slug):
				self.map_role(slug)
				dash = self.dashboard()
				self.assertEqual(dash["role"], slug)
				self.assertEqual(self.shown(dash), FULL_HOME[slug])
				self.assertEqual(self.roles, [V2_ROLE])

	def test_administrator_and_system_manager_keep_the_admin_home(self):
		# Frappe's get_roles("Administrator") returns every role on the site, mapped ones included.
		self.map_role("store-keeper")
		self.roles = [V2_ROLE, "BuildSuite Administrator", "Projects User", "System Manager"]
		for user in ("Administrator", USER):
			with self.subTest(user=user):
				self.user, self.persona = user, None
				dash = self.dashboard()
				self.assertEqual(dash["role"], "admin")
				self.assertEqual(self.shown(dash), FULL_HOME["admin"])
				self.use_persona("qs")  # a Persona they were given still wins
				self.assertEqual(self.role(), "qs")

	def test_enabled_persona_takes_precedence(self):
		self.map_role("director")
		for slug in ("qs", "custom-persona"):
			with self.subTest(slug=slug):
				self.use_persona(slug)
				self.assertEqual(self.role(), slug)
		self.use_persona(None)  # an enabled Persona without a slug still rules out the site map
		self.assertEqual(self.role(), "site-engineer")

	def test_disabled_persona_gives_way_to_the_site_map(self):
		self.map_role("director")
		self.use_persona("qs", enabled=0)
		self.assertEqual(self.role(), "director")

	def test_malformed_allowed_roles_fail_closed(self):
		self.map_role("director")
		for setting in (None, V2_ROLE, {V2_ROLE: True}, [], [V2_ROLE, 1], [V2_ROLE, " "], ["Unheld"]):
			with self.subTest(setting=setting):
				self.conf["buildsuite_allowed_roles"] = setting
				self.roles[:] = [V2_ROLE]
				self.assertEqual(self.role(), "site-engineer")
				self.roles.append("System Manager")
				self.assertEqual(self.role(), "admin")

	def test_unknown_mapped_slug_falls_back(self):
		self.map_role("superuser")
		self.assertEqual(self.role(), "site-engineer")


class TestHomeEntry(HomeCase):
	def test_user_who_may_not_open_the_app_is_refused(self):
		# A System User of another app who can read every doctype Home counts.
		self.roles = ["Accounts Manager", "Projects Manager", "System User"]
		for case in ("no persona", "disabled persona", "malformed allowlist"):
			with self.subTest(case=case):
				if case == "disabled persona":
					self.use_persona("director", enabled=0)
				if case == "malformed allowlist":
					self.conf["buildsuite_allowed_roles"] = "Projects Manager"
				with self.assertRaises(Refused):
					self.dashboard()
				self.assertEqual(self.site.queries, [])

	def test_every_way_into_the_app_opens_home(self):
		self.roles = ["System Manager"]
		self.assertEqual(self.dashboard()["role"], "admin")
		self.roles = [V2_ROLE]
		self.conf["buildsuite_allowed_roles"] = [V2_ROLE]
		self.assertEqual(self.dashboard()["role"], "site-engineer")
		self.conf.clear()
		self.use_persona("custom-persona")
		self.assertEqual(self.dashboard()["role"], "custom-persona")


class TestHomeReadGating(HomeCase):
	def test_full_read_keeps_every_tile_and_alert(self):
		for slug, expected in FULL_HOME.items():
			with self.subTest(role=slug):
				self.use_persona(slug)
				self.assertEqual(self.shown(self.dashboard()), expected)

	def test_full_read_keeps_the_figures(self):
		self.use_persona("director")
		dash = self.dashboard()
		self.assertEqual([t["value"] for t in dash["snapshot"]], [2, 2, 2 * RECEIVABLE, 2 * PAYABLE])
		self.assertEqual([a["value"] for a in dash["alerts"]], [2, 2, 2])
		self.assertEqual(
			dash["kpis"],
			{
				"active_projects": 2,
				"open_tasks": 2,
				"overdue_tasks": 2,
				"pending_scos": 2,
				"progress_today": 2,
				"users": 1,
				"total_order_book": 2 * BOQ_AMOUNT,
			},
		)
		self.assertEqual([p["budget"] for p in dash["projects"]], [BOQ_AMOUNT] * 2)
		self.assertEqual([p["client"] for p in dash["projects"]], [CLIENT_NAME] * 2)
		self.assertEqual([s["impact"] for s in dash["pending_scos"]], [SCO_IMPACT] * 2)
		self.assertEqual([t["assignee"] for t in dash["tasks_in_progress"]], [USER] * 2)
		self.use_persona("accountant")
		self.assertEqual(self.tile(self.dashboard(), "Cash & bank"), BANK_BALANCE)
		self.use_persona("procurement")
		self.assertEqual(self.tile(self.dashboard(), "On order"), 2 * ON_ORDER)

	def test_a_readable_doctype_with_no_records_is_a_real_zero(self):
		for doctype in ("Sales Invoice", "Scope Change Order", "GL Entry"):
			self.site.docs[doctype] = []
		self.use_persona("director")
		dash = self.dashboard()
		self.assertEqual(self.tile(dash, "Receivables"), 0)
		self.assertEqual(dash["kpis"]["pending_scos"], 0)
		self.use_persona("accountant")
		self.assertEqual(self.tile(self.dashboard(), "Cash & bank"), 0)

	def test_director_sees_only_figures_they_can_read(self):
		self.site.read = {"Project", "BOQ"}
		self.use_persona("director")
		dash = self.dashboard()
		self.assertEqual(self.shown(dash), (["Active projects", "Projects at risk"], []))
		self.assertEqual(dash["kpis"]["total_order_book"], 2 * BOQ_AMOUNT)
		self.assertNowhere(dash, RECEIVABLE, PAYABLE, BANK_BALANCE, ON_ORDER, SCO_IMPACT, CLIENT, CLIENT_NAME)

	def test_mapped_qs_sees_only_figures_they_can_read(self):
		self.conf.update(buildsuite_allowed_roles=[V2_ROLE], buildsuite_role_persona_slug_map={V2_ROLE: "qs"})
		self.site.read = {"Project", "BOQ", "Measurement Book"}
		dash = self.dashboard()
		self.assertEqual(self.shown(dash), (FULL_HOME["qs"][0], ["mbs", "drafts"]))
		self.assertNowhere(dash, RECEIVABLE, PAYABLE, BANK_BALANCE, ON_ORDER, SCO_IMPACT)

	def test_no_figure_survives_without_read(self):
		for missing in (False, True):
			for slug in FULL_HOME:
				with self.subTest(role=slug, doctypes_missing=missing):
					self.site = FakeSite()
					self.site.read = set()
					if missing:
						self.site.docs = {}
					self.use_persona(slug)
					dash = self.dashboard()
					self.assertEqual(self.shown(dash), ([], []))
					self.assertEqual(set(dash["kpis"].values()), {None})
					for key in ("projects", "pending_scos", "tasks_in_progress"):
						self.assertEqual(dash[key], [])
					self.assertEqual(self.site.balance_reads, [])
					self.assertTrue(dash["cta"]["to"])

	def test_each_tile_and_alert_needs_its_own_doctype(self):
		# Cut one doctype at a time to select: exactly the figures built on it go, and nothing else.
		backing = {
			"Sales Invoice": {"Receivables", "recv"},
			"Purchase Invoice": {"Payables"},
			"Account": {"Cash & bank"},
			"GL Entry": {"Cash & bank"},
			"Expense Entry": {"Expenses to verify", "exp"},
			"Petty Cash Request": {"petty"},
			"BOQ": {"Draft BOQs", "Approved BOQs", "drafts"},
			"Measurement Book": {"MBs to certify", "mbs"},
			"Estimate Template": {"Estimate templates", "templates"},
			"Assembly": {"Assemblies", "assemblies"},
			"Purchase Order": {"On order", "Overdue deliveries", "Deliveries open"}
			| {"overdue-del", "on-order", "open-del", "deliveries"},
			"Purchase Receipt": {"Received this week", "received"},
			"Material Request": {"MRs to approve", "MRs awaiting approval", "mrs"},
			"Stage Planning": {"Pending stage approvals", "Stage approvals", "stages"},
			"Scope Change Order": {"sco"},
			"User": {"Users"},
			"Employee": {"Active workers", "workers"},
			"Overtime Attendance Register": {"Overtime (hrs) this week", "ot"},
			"Field Attendance": {"Attendance today", "Attendance this week", "att", "att-week"},
			"Task": {"Open tasks", "My open tasks", "Due this week", "Overdue", "overdue"},
			"Task Progress Entry": {"Progress today", "progress"},
		}
		for doctype, gone in backing.items():
			for slug, (tiles, alerts) in FULL_HOME.items():
				with self.subTest(doctype=doctype, role=slug):
					self.site = FakeSite()
					self.site.read.discard(doctype)
					self.site.select.add(doctype)
					self.use_persona(slug)
					expected = [t for t in tiles if t not in gone], [a for a in alerts if a not in gone]
					self.assertEqual(self.shown(self.dashboard()), expected)

	def test_select_for_a_link_picker_is_not_read(self):
		self.site.select = self.site.read - {"Project"}
		self.site.read = {"Project"}
		for slug, (tiles, _alerts) in FULL_HOME.items():
			with self.subTest(role=slug):
				self.use_persona(slug)
				dash = self.dashboard()
				from_project = [t for t in tiles if t in ("Active projects", "Projects at risk")]
				self.assertEqual(self.shown(dash), (from_project, []))
				self.assertEqual(dash["kpis"].pop("active_projects"), 2)
				self.assertEqual(set(dash["kpis"].values()), {None})
				self.assertEqual([p["budget"] for p in dash["projects"]], [None, None])
				self.assertEqual(dash["pending_scos"] + dash["tasks_in_progress"], [])
				self.assertEqual(self.site.balance_reads, [])
				self.assertNowhere(dash, CLIENT, CLIENT_NAME)

	def test_project_scoped_figures_need_read_on_project(self):
		# With no readable project there is no scope to count in, and "0 overdue" would be a lie.
		self.site.read.discard("Project")
		self.use_persona("store-keeper")
		dash = self.dashboard()
		self.assertEqual(self.shown(dash), ([], []))
		self.assertIsNone(dash["kpis"]["active_projects"])
		self.assertIsNone(dash["kpis"]["total_order_book"])
		self.assertEqual(dash["pending_scos"] + dash["tasks_in_progress"], [])
		self.assertEqual([q for q in self.site.queries if "project" in q[1]], [])

	def test_no_projects_is_a_real_zero_without_a_query(self):
		self.site.docs["Project"] = []
		self.use_persona("director")
		dash = self.dashboard()
		for kpi in ("active_projects", "open_tasks", "pending_scos", "total_order_book"):
			self.assertEqual(dash["kpis"][kpi], 0)
		self.assertEqual(dash["pending_scos"] + dash["tasks_in_progress"], [])
		self.assertEqual([q for q in self.site.queries if "project" in q[1]], [])
		self.site.read.discard("BOQ")
		self.assertIsNone(self.dashboard()["kpis"]["total_order_book"])

	def test_cash_is_todays_company_currency_balance(self):
		usd = Row(self.site.docs["Account"][0], name="Bank - USD")
		cases = {
			"foreign account": (
				usd,
				dict(account=usd.name, balance=100.0, company_balance=370000.0),
				370000.0,
			),
			"entry dated ahead": (None, dict(posting_date="2026-09-01"), 0),
			"date in the request": (None, None, 0),
		}
		self.use_persona("accountant")
		for case, (account, entry, extra) in cases.items():
			with self.subTest(case=case):
				self.site = FakeSite()
				if account:
					self.site.docs["Account"].append(account)
				if entry:
					self.site.docs["GL Entry"].append(Row(self.site.docs["GL Entry"][0], **entry))
				else:
					self.site.form_dict["date"] = "2020-01-01"
				self.assertEqual(self.tile(self.dashboard(), "Cash & bank"), BANK_BALANCE + extra)

	def test_team_scoped_user_gets_no_figures_from_other_projects(self):
		self.site.rules = {
			"Project": lambda d: d.name == MINE,
			"Task Progress Entry": lambda d: d.project == MINE,  # permissions/task_progress_entry.py
		}
		for slug, expected in {
			"pm": [1, 1, 1, 1],
			"qs": [0, 1, 1, 1],
			"foreman": [1, 1, 1, 1],
			"procurement": [1, 1, ON_ORDER, 1],
		}.items():
			with self.subTest(role=slug):
				self.use_persona(slug)
				dash = self.dashboard()
				self.assertEqual([t["value"] for t in dash["snapshot"]], expected)
				self.assertEqual(dash["kpis"]["progress_today"], 1)
				self.assertEqual(dash["kpis"]["pending_scos"], 1)
				self.assertEqual(dash["kpis"]["total_order_book"], BOQ_AMOUNT)
				self.assertEqual([p["id"] for p in dash["projects"]], [MINE])
				self.assertNotIn(OTHERS, json.dumps(dash))
		self.use_persona("hr-manager")
		self.assertEqual(self.tile(self.dashboard(), "Attendance this week"), 1)
		self.assertEqual(self.tile(self.dashboard(), "Overtime (hrs) this week"), 3)
		self.use_persona("accountant")
		self.assertEqual(self.tile(self.dashboard(), "Expenses to verify"), 1)

	def test_record_level_permissions_limit_the_figures(self):
		# has_permission(doctype) is True for an if_owner grant, a User Permission and a single share,
		# so the doctype check alone would still hand these callers the company total.
		def own(record):
			return record.owner == USER

		self.site.rules = {"Sales Invoice": own, "Scope Change Order": own, "Petty Cash Request": own}
		self.site.docs["GL Entry"].append(Row(self.site.docs["GL Entry"][0], name="GL-2", project=OTHERS))
		self.site.rules["GL Entry"] = lambda d: d.project != OTHERS
		self.site.read.discard("Purchase Invoice")
		self.site.shared = {"Purchase Invoice": {f"Purchase Invoice-{MINE}"}}
		self.use_persona("accountant")
		dash = self.dashboard()
		self.assertEqual(self.tile(dash, "Receivables"), RECEIVABLE)
		self.assertEqual(self.tile(dash, "Payables"), PAYABLE)
		self.assertEqual(self.tile(dash, "Cash & bank"), BANK_BALANCE)
		self.assertEqual({a["key"]: a["value"] for a in dash["alerts"]}, {"exp": 2, "petty": 1, "recv": 1})
		self.assertEqual([s["id"] for s in dash["pending_scos"]], [f"Scope Change Order-{MINE}"])

	def test_amount_above_the_callers_permlevel_is_omitted(self):
		self.site.permlevels = {
			("Sales Invoice", "outstanding_amount"): 2,
			("Purchase Order", "grand_total"): 2,
		}
		self.use_persona("director")
		self.assertEqual(
			self.shown(self.dashboard()),
			(["Active projects", "Projects at risk", "Payables"], ["stages", "sco"]),
		)
		self.use_persona("procurement")
		dash = self.dashboard()
		self.assertNotIn("On order", self.shown(dash)[0])
		self.assertEqual(self.shown(dash)[1], FULL_HOME["procurement"][1])
		self.assertNowhere(dash, ON_ORDER)


class TestLegacyDashboardFields(HomeCase):
	"""kpis / projects / pending_scos go to every caller, whatever their role's tiles are."""

	def test_storekeeper_gets_no_budget_order_book_scope_change_or_client(self):
		self.conf.update(
			buildsuite_allowed_roles=[V2_ROLE], buildsuite_role_persona_slug_map={V2_ROLE: "store-keeper"}
		)
		self.site.read = {"Project", "Purchase Order", "Purchase Receipt"}
		self.site.permlevels = {("Project", "estimated_costing"): 2}
		dash = self.dashboard()
		self.assertEqual([p["id"] for p in dash["projects"]], [MINE, OTHERS])
		for project in dash["projects"]:
			self.assertNotEqual(project.get("budget"), 0)
			self.assertIsNone(project.get("budget"))
			self.assertIsNone(project.get("client"))
		self.assertNotEqual(dash["kpis"].get("total_order_book"), 0)
		self.assertIsNone(dash["kpis"].get("total_order_book"))
		self.assertNotEqual(dash["kpis"].get("pending_scos"), 0)
		self.assertIsNone(dash["kpis"].get("pending_scos"))
		self.assertEqual(dash["pending_scos"], [])
		self.assertNowhere(dash, BOQ_AMOUNT, COST_AMOUNT, SCO_IMPACT, CLIENT, CLIENT_NAME)
		self.assertEqual(self.shown(dash), FULL_HOME["store-keeper"])

	def test_estimated_cost_does_not_stand_in_for_an_unreadable_boq(self):
		self.use_persona("store-keeper")
		for hide in ("doctype", "field"):
			with self.subTest(hide=hide):
				self.site = FakeSite()
				if hide == "doctype":
					self.site.read.discard("BOQ")
				else:
					self.site.permlevels = {("BOQ", "planned_amount"): 2}
				dash = self.dashboard()
				self.assertEqual([p["budget"] for p in dash["projects"]], [None, None])
				self.assertIsNone(dash["kpis"]["total_order_book"])
				self.assertNowhere(dash, BOQ_AMOUNT, COST_AMOUNT)

	def test_refused_boq_query_is_not_a_project_without_a_boq(self):
		# The amount is readable but the filter field is not, so Frappe refuses the query itself.
		self.site.permlevels = {("BOQ", "project"): 2}
		self.use_persona("director")
		dash = self.dashboard()
		self.assertEqual([p["budget"] for p in dash["projects"]], [None, None])
		self.assertIsNone(dash["kpis"]["total_order_book"])
		self.assertNowhere(dash, BOQ_AMOUNT, COST_AMOUNT)

	def test_unreadable_estimated_cost_hides_only_the_projects_that_rely_on_it(self):
		self.site.docs["BOQ"].pop()  # the other project has no BOQ, so its budget is the estimated cost
		self.use_persona("director")
		self.assertEqual([p["budget"] for p in self.dashboard()["projects"]], [BOQ_AMOUNT, COST_AMOUNT])
		self.site.permlevels = {("Project", "estimated_costing"): 2}
		dash = self.dashboard()
		self.assertEqual([p["budget"] for p in dash["projects"]], [BOQ_AMOUNT, None])
		self.assertIsNone(dash["kpis"]["total_order_book"])  # a partial total would read as the whole

	def test_scope_change_impact_above_the_callers_permlevel_is_not_zero(self):
		self.site.permlevels = {("Scope Change Order", "impact"): 2}
		self.use_persona("director")
		dash = self.dashboard()
		self.assertEqual([s["title"] for s in dash["pending_scos"]], ["Extra floor"] * 2)
		self.assertEqual([s["impact"] for s in dash["pending_scos"]], [None, None])

	def test_client_the_caller_cannot_open_is_not_named(self):
		self.site.rules["Customer"] = lambda d: False
		self.use_persona("director")
		dash = self.dashboard()
		self.assertEqual([p["client"] for p in dash["projects"]], [None, None])
		self.assertNowhere(dash, CLIENT, CLIENT_NAME)


if __name__ == "__main__":
	unittest.main()
