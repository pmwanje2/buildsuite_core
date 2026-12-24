"""Site-configured app entry and report grants, without a Frappe site."""

import sys
import unittest
from importlib.util import module_from_spec, spec_from_file_location
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

ROLE = "Site Surveyor"
OTHER = "Site Planner"


class Config(dict):
	__getattr__ = dict.get


def load_module(name, path):
	spec = spec_from_file_location(name, Path(__file__).resolve().parents[1] / path)
	module = module_from_spec(spec)
	sys.modules[name] = module
	spec.loader.exec_module(module)
	return module


class TestAllowedRolesEntry(unittest.TestCase):
	def setUp(self):
		self.conf = Config(buildsuite_allowed_roles=[ROLE], buildsuite_role_persona_slug_map={ROLE: "qs"})
		self.roles = [ROLE]
		# Only read APIs are available. Any User or Has Role write fails the test.
		self.frappe = SimpleNamespace(
			conf=self.conf,
			session=SimpleNamespace(user="surveyor@example.com"),
			get_roles=lambda: self.roles,
			db=SimpleNamespace(get_value=Mock(return_value=None), exists=lambda *args: True),
			log_error=Mock(),
			whitelist=lambda **kwargs: lambda fn: fn,
			_dict=Config,
			_=lambda msg, args: msg.format(*args),
		)
		modules = {
			"frappe": self.frappe,
			"buildsuite_core.permissions.resource_map": SimpleNamespace(RESOURCE_DOCTYPES={}),
			"buildsuite_core.permissions.setup": SimpleNamespace(BUILDSUITE_ROLES=()),
		}
		self.enterContext(patch.dict(sys.modules, modules))
		self.permission = load_module("buildsuite_core.api.permission", "api/permission.py")
		self.reports = load_module("buildsuite_core.report_access", "report_access.py")
		self.reports.ROUTE_TO_REPORT = {}

	def load_page(self):
		"""The /core page controller, with the boot helpers it only needs after the access check."""

		def throw(message, exception=RuntimeError):
			raise exception(message)

		self.frappe.PermissionError = type("PermissionError", (Exception,), {})
		self.frappe.throw = throw
		self.frappe._ = lambda message, args=(): message.format(*args)
		boot = Mock()
		helpers = ("frappe.translate", "frappe.utils", "frappe.utils.jinja_globals", "buildsuite_core.sdk")
		self.enterContext(patch.dict(sys.modules, dict.fromkeys(helpers, boot)))
		return load_module("buildsuite_core.www.core", "www/core.py")

	def test_configured_entry_without_persona(self):
		for setting in ([ROLE], (f" {ROLE} ",), {ROLE}):
			with self.subTest(setting=setting):
				self.conf["buildsuite_allowed_roles"] = setting
				self.assertTrue(self.permission.has_app_permission())

	def test_slug_is_navigation_only(self):
		context = self.permission.get_access_context()
		self.assertEqual(context.persona_slug, "qs")
		self.assertIsNone(context.persona)
		self.assertEqual(context.roles, [ROLE])
		self.frappe.log_error.assert_not_called()
		self.assertTrue(context.allowed)

	def test_only_held_and_configured_roles_supply_valid_slugs(self):
		self.roles.append(OTHER)
		for mapping in (None, [ROLE], {OTHER: "pm"}, {"Unheld": "pm"}, {ROLE: 1}, {ROLE: " "}):
			with self.subTest(mapping=mapping):
				self.conf["buildsuite_role_persona_slug_map"] = mapping
				self.assertIsNone(self.permission.get_access_context().persona_slug)

	def test_enabled_persona_takes_precedence_and_still_admits_other_roles(self):
		self.frappe.db.get_value.side_effect = lambda dt, name, field, **kw: (
			"Planner"
			if dt == "User"
			else "pm"
			if field == "slug"
			else Config(name="Planner", slug="pm", enabled=1)
		)
		self.assertEqual(self.permission.get_access_context().persona_slug, "pm")
		self.roles.clear()
		self.assertTrue(self.permission.has_app_permission())

	def test_disabled_persona_does_not_override_a_configured_slug(self):
		self.frappe.db.get_value.side_effect = lambda dt, name, field, **kw: (
			"Old" if dt == "User" else "old" if field == "slug" else Config(enabled=0)
		)
		self.assertEqual(self.permission.get_access_context().persona_slug, "qs")
		self.roles.clear()
		self.assertFalse(self.permission.has_app_permission())

	def test_unrelated_role_is_refused_without_an_error_log(self):
		self.roles[:] = [OTHER]
		self.conf["buildsuite_role_persona_slug_map"] = {OTHER: "pm"}
		context = self.permission.get_access_context()
		self.assertFalse(context.allowed)
		self.assertEqual(context.reason, "missing_role")
		self.assertIsNone(context.persona_slug)
		self.assertIs(self.permission.has_app_permission(), False)
		self.frappe.log_error.assert_not_called()

	def test_refused_app_tiles_are_hidden_without_an_error_log(self):
		tiles = load_module("buildsuite_core.hooks", "hooks.py").add_to_apps_screen
		self.assertEqual([tile["name"] for tile in tiles], ["buildsuite_core", "buildsuite_todo"])
		for roles, shown in (([OTHER], False), ([ROLE], True)):
			self.roles[:] = roles
			for tile in tiles:
				with self.subTest(tile=tile["name"], roles=roles):
					module, function = tile["has_permission"].rsplit(".", 1)
					self.assertIs(getattr(sys.modules[module], function)(), shown)
		self.frappe.log_error.assert_not_called()

	def test_refused_page_raises_permission_error_without_an_error_log(self):
		page = self.load_page()
		self.conf["developer_mode"] = 1
		self.roles[:] = [OTHER]
		for answer in (page.get_context, page.get_context_for_dev):
			with self.subTest(answer=answer.__name__):
				with self.assertRaises(self.frappe.PermissionError) as refusal:
					answer()
				self.assertEqual(
					str(refusal.exception), "You do not have permission to access BuildSuite Core"
				)
		self.frappe.log_error.assert_not_called()

	def load_desk(self):
		"""Ask for the apps as Frappe does on a desk page load: `frappe.boot.get_app_data` asks for
		the first tile, `frappe.apps.get_apps` for each tile, and get_apps logs what a check raises."""
		tiles = load_module("buildsuite_core.hooks", "hooks.py").add_to_apps_screen

		def allowed(tile):
			module, function = tile["has_permission"].rsplit(".", 1)
			return getattr(sys.modules[module], function)()

		shown = []
		for tile in tiles:
			try:
				if allowed(tile):
					shown.append(tile["name"])
			except Exception:
				self.frappe.log_error(f"Failed to call has_permission hook for {tile['name']}")
		return shown, lambda: allowed(tiles[0])

	def test_page_load_by_an_unrelated_user_writes_no_error_log(self):
		for roles in ([], ["Desk User"], ["Accounts User", "Sales User"]):
			with self.subTest(roles=roles):
				self.roles[:] = roles
				shown, boot_check = self.load_desk()
				self.assertEqual(shown, [])
				self.assertIs(boot_check(), False)
				self.frappe.log_error.assert_not_called()

	def test_a_real_error_on_page_load_is_still_logged(self):
		self.frappe.get_roles = Mock(side_effect=RuntimeError("database gone"))
		shown, _boot_check = self.load_desk()
		self.assertEqual(shown, [])
		self.assertEqual(
			[call.args[0] for call in self.frappe.log_error.call_args_list],
			[
				"Failed to call has_permission hook for buildsuite_core",
				"Failed to call has_permission hook for buildsuite_todo",
			],
		)

	def test_a_real_failure_is_not_turned_into_a_refusal(self):
		# The app list logs it. For the page itself, Frappe's website renderer shows an error page.
		self.frappe.get_roles = Mock(side_effect=RuntimeError("database gone"))
		page = self.load_page()
		for answer in (self.permission.has_app_permission, page.get_context):
			with self.subTest(answer=answer.__name__), self.assertRaisesRegex(RuntimeError, "database gone"):
				answer()

	def test_malformed_or_absent_roles_fail_closed(self):
		self.conf.clear()
		self.assertFalse(self.permission.has_app_permission())
		for setting in (None, ROLE, {ROLE: True}, 1, [], [ROLE, 1], [ROLE, " "]):
			with self.subTest(setting=setting):
				self.conf["buildsuite_allowed_roles"] = setting
				self.assertFalse(self.permission.has_app_permission())

	def test_guest_always_denied(self):
		self.frappe.session.user = "Guest"
		self.assertFalse(self.permission.has_app_permission())
		self.assertFalse(self.permission.get_access_context().allowed)
		self.frappe.db.get_value.assert_not_called()

	def test_only_existing_configured_report_grants_survive_workspace_validation(self):
		self.conf["buildsuite_allowed_roles"] = [ROLE, OTHER]
		self.reports._report_workspaces = lambda name: {"costs"}
		self.reports._workspace_roles = lambda slug: {"Workspace Role"}
		self.frappe.get_all = Mock(return_value=[ROLE, "Unconfigured"])
		visible, resolved, _ = self.reports._grantable_roles("Costs")
		self.assertTrue(resolved)
		self.assertIn(ROLE, visible)
		self.assertNotIn(OTHER, visible)
		self.assertNotIn("Unconfigured", visible)
		self.frappe.get_all.assert_called_once_with(
			"Has Role",
			filters={"parenttype": "Report", "parentfield": "roles", "parent": "Costs"},
			pluck="role",
		)

	def test_native_report_permissions_still_gate_routes(self):
		self.reports.ROUTE_TO_REPORT = {"/costs": "Costs", "/plan": "Plan"}
		grants = {"Costs": [ROLE], "Plan": [OTHER]}
		self.frappe.get_cached_doc = lambda dt, name: SimpleNamespace(
			roles=[Config(role=role) for role in grants[name]],
			is_permitted=lambda: bool(set(self.roles).intersection(grants[name])),
		)
		self.assertEqual(self.permission.get_access_context().report_routes, ["/costs"])

	def test_configured_entry_needs_explicit_report_role_and_native_permission(self):
		self.reports.ROUTE_TO_REPORT = {"/costs": "Costs"}
		for grants, native in (([], True), ([OTHER], True), ([ROLE], False)):
			with self.subTest(grants=grants, native=native):
				report = SimpleNamespace(roles=[Config(role=r) for r in grants], is_permitted=lambda: native)
				self.frappe.get_cached_doc = lambda dt, name: report
				self.assertFalse(self.reports.is_route_permitted("/costs"))

	def test_missing_report_anchor_does_not_grant_configured_role_a_route(self):
		self.reports.ROUTE_TO_REPORT = {"/costs": "Costs"}
		self.frappe.db.exists = lambda *args: False
		self.assertFalse(self.reports.is_route_permitted("/costs"))
		self.roles[:] = ["System Manager"]
		self.assertTrue(self.permission.has_app_permission())
		self.assertTrue(self.reports.is_route_permitted("/costs"))


if __name__ == "__main__":
	unittest.main()
