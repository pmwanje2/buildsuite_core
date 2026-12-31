"""Employee User Permission cleanup removes only blanket rows, without a Frappe site."""

from __future__ import annotations

import ast
import contextlib
import importlib.util
import io
import sys
import types
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

ROOT = Path(__file__).resolve().parents[2]

EXPECTED_ROSTER_ROLES = frozenset(
	{
		"BuildSuite Administrator",
		"BuildSuite HR Manager",
		"BuildSuite PM",
		"BuildSuite Site Engineer",
	}
)


class _Row(dict):
	__getattr__ = dict.get


def _load_module(name: str, rel_path: str):
	spec = importlib.util.spec_from_file_location(name, ROOT / "buildsuite_core" / rel_path)
	module = importlib.util.module_from_spec(spec)
	sys.modules[name] = module
	spec.loader.exec_module(module)
	return module


class TestEmployeePermissions(unittest.TestCase):
	def setUp(self):
		self.rows: list[_Row] = []
		self.roles_by_user: dict[str, list[str]] = {}

		def _get_all(doctype, filters=None, fields=None):
			self.assertEqual(doctype, "User Permission")
			filters = filters or {}
			matched = [
				row for row in self.rows if all(row.get(key) == value for key, value in filters.items())
			]
			if fields:
				return [_Row({field: row.get(field) for field in fields}) for row in matched]
			return [_Row(row) for row in matched]

		def _delete(doctype, filters):
			self.assertEqual(doctype, "User Permission")
			self.rows = [
				row for row in self.rows if not all(row.get(key) == value for key, value in filters.items())
			]

		frappe = types.ModuleType("frappe")
		frappe.get_roles = lambda user=None: list(self.roles_by_user.get(user, []))
		frappe.get_all = Mock(side_effect=_get_all)
		frappe.db = types.SimpleNamespace(delete=Mock(side_effect=_delete))
		frappe.clear_cache = Mock()
		self.frappe = frappe

		buildsuite = types.ModuleType("buildsuite_core")
		buildsuite.__path__ = []
		permissions = types.ModuleType("buildsuite_core.permissions")
		permissions.__path__ = []
		utils = types.ModuleType("buildsuite_core.utils")
		utils.__path__ = []
		patches = types.ModuleType("buildsuite_core.patches")
		patches.__path__ = []
		modules = {
			"frappe": frappe,
			"buildsuite_core": buildsuite,
			"buildsuite_core.permissions": permissions,
			"buildsuite_core.utils": utils,
			"buildsuite_core.patches": patches,
		}
		self.enterContext(patch.dict(sys.modules, modules))
		self.setup_mod = _load_module("buildsuite_core.permissions.setup", "permissions/setup.py")
		self.emp_perms = _load_module(
			"buildsuite_core.utils.employee_permissions", "utils/employee_permissions.py"
		)
		self.patch_mod = _load_module(
			"buildsuite_core.patches.drop_manager_employee_user_permissions",
			"patches/drop_manager_employee_user_permissions.py",
		)

	def _insert_row(
		self,
		name: str,
		user: str | None,
		*,
		allow: str = "Employee",
		for_value: str = "HR-EMP-00001",
		apply_to_all_doctypes=1,
		applicable_for=None,
	) -> _Row:
		row = _Row(
			name=name,
			user=user,
			allow=allow,
			for_value=for_value,
			apply_to_all_doctypes=apply_to_all_doctypes,
			applicable_for=applicable_for,
		)
		self.rows.append(row)
		return row

	def _run_hook(self, doc: _Row):
		self.emp_perms.drop_self_service_for_managers(doc, "after_insert")

	def _run_patch(self) -> str:
		buf = io.StringIO()
		with contextlib.redirect_stdout(buf):
			self.patch_mod.execute()
		return buf.getvalue()

	def _row_names(self) -> list[str]:
		return [row.name for row in self.rows]

	def test_hook_registration_matches_employee_permissions_handler(self):
		tree = ast.parse((ROOT / "buildsuite_core" / "hooks.py").read_text(encoding="utf-8"))
		assignment = next(
			node
			for node in tree.body
			if isinstance(node, ast.Assign)
			and any(isinstance(target, ast.Name) and target.id == "doc_events" for target in node.targets)
		)
		doc_events = ast.literal_eval(assignment.value)
		self.assertEqual(
			doc_events["User Permission"]["after_insert"],
			"buildsuite_core.utils.employee_permissions.drop_self_service_for_managers",
		)

	def test_each_roster_role_drops_blanket_and_keeps_single_doctype_row(self):
		self.assertEqual(self.emp_perms.ROSTER_ROLES, EXPECTED_ROSTER_ROLES)

		for idx, role in enumerate(sorted(EXPECTED_ROSTER_ROLES), start=1):
			with self.subTest(role=role):
				self.rows.clear()
				self.frappe.db.delete.reset_mock()
				self.frappe.clear_cache.reset_mock()
				user = f"manager-{idx}@example.com"
				self.roles_by_user[user] = [role]

				blanket = self._insert_row(
					f"UP-BLANKET-{idx}",
					user,
					apply_to_all_doctypes=1,
					applicable_for=None,
				)
				self._run_hook(blanket)
				self.assertNotIn(blanket.name, self._row_names())
				self.frappe.db.delete.assert_called_once_with("User Permission", {"name": blanket.name})
				self.frappe.clear_cache.assert_called_once_with(user=user)

				for doctype in ("Leave Application", "Employee"):
					with self.subTest(applicable_for=doctype):
						self.frappe.db.delete.reset_mock()
						self.frappe.clear_cache.reset_mock()
						scoped = self._insert_row(
							f"UP-SCOPED-{idx}-{doctype}",
							user,
							apply_to_all_doctypes=0,
							applicable_for=doctype,
						)
						self._run_hook(scoped)
						self.assertIn(scoped.name, self._row_names())
						self.frappe.db.delete.assert_not_called()
						self.frappe.clear_cache.assert_not_called()

	def test_row_without_applicable_for_and_unchecked_flag_is_dropped(self):
		user = "hr@example.com"
		self.roles_by_user[user] = ["BuildSuite HR Manager"]

		for idx, applicable_for in enumerate((None, "", "   "), start=1):
			with self.subTest(applicable_for=applicable_for):
				self.rows.clear()
				self.frappe.db.delete.reset_mock()
				self.frappe.clear_cache.reset_mock()
				row = self._insert_row(
					f"UP-EMPTY-{idx}",
					user,
					apply_to_all_doctypes=0,
					applicable_for=applicable_for,
				)
				self._run_hook(row)
				self.assertEqual(self._row_names(), [])
				self.frappe.db.delete.assert_called_once_with("User Permission", {"name": row.name})
				self.frappe.clear_cache.assert_called_once_with(user=user)

	def test_row_with_apply_to_all_checked_is_dropped_even_with_applicable_for(self):
		user = "pm@example.com"
		self.roles_by_user[user] = ["BuildSuite PM"]
		row = self._insert_row(
			"UP-ALL-CHECKED",
			user,
			apply_to_all_doctypes=1,
			applicable_for="Leave Application",
		)
		self._run_hook(row)
		self.assertEqual(self._row_names(), [])
		self.frappe.db.delete.assert_called_once_with("User Permission", {"name": row.name})
		self.frappe.clear_cache.assert_called_once_with(user=user)

	def test_login_without_roster_role_keeps_all_employee_permissions(self):
		for idx, roles in enumerate(([], ["Employee"], ["BuildSuite Foreman"], ["BuildSuite Director"]), 1):
			with self.subTest(roles=roles):
				self.rows.clear()
				self.frappe.db.delete.reset_mock()
				self.frappe.clear_cache.reset_mock()
				user = f"worker-{idx}@example.com"
				self.roles_by_user[user] = roles

				blanket = self._insert_row(
					f"UP-W-BLANKET-{idx}", user, apply_to_all_doctypes=1, applicable_for=None
				)
				unchecked_empty = self._insert_row(
					f"UP-W-EMPTY-{idx}", user, apply_to_all_doctypes=0, applicable_for=""
				)
				scoped = self._insert_row(
					f"UP-W-SCOPED-{idx}", user, apply_to_all_doctypes=0, applicable_for="Leave Application"
				)
				for doc in (blanket, unchecked_empty, scoped):
					self._run_hook(doc)

				self.assertEqual(self._row_names(), [blanket.name, unchecked_empty.name, scoped.name])
				self.frappe.db.delete.assert_not_called()
				self.frappe.clear_cache.assert_not_called()

	def test_other_allow_values_and_blank_user_are_never_touched(self):
		user = "admin@example.com"
		self.roles_by_user[user] = ["BuildSuite Administrator"]

		rows = [
			self._insert_row(
				"UP-COMPANY",
				user,
				allow="Company",
				for_value="Default Company",
				apply_to_all_doctypes=1,
				applicable_for=None,
			),
			self._insert_row(
				"UP-PROJECT",
				user,
				allow="Project",
				for_value="PROJ-0001",
				apply_to_all_doctypes=0,
				applicable_for=None,
			),
			self._insert_row(
				"UP-NO-USER",
				"",
				allow="Employee",
				apply_to_all_doctypes=1,
				applicable_for=None,
			),
		]
		for doc in rows:
			self._run_hook(doc)

		self.assertEqual(self._row_names(), [r.name for r in rows])
		self.frappe.db.delete.assert_not_called()
		self.frappe.clear_cache.assert_not_called()

	def test_cache_is_cleared_only_when_something_was_deleted(self):
		manager = "site@example.com"
		self.roles_by_user[manager] = ["BuildSuite Site Engineer"]

		with self.subTest("hook_noop_does_not_clear_cache"):
			self.rows.clear()
			self.frappe.db.delete.reset_mock()
			self.frappe.clear_cache.reset_mock()
			scoped = self._insert_row(
				"UP-SCOPED",
				manager,
				apply_to_all_doctypes=0,
				applicable_for="Leave Application",
			)
			self._run_hook(scoped)
			self.frappe.clear_cache.assert_not_called()

		with self.subTest("patch_noop_does_not_clear_cache"):
			self.rows.clear()
			self.frappe.db.delete.reset_mock()
			self.frappe.clear_cache.reset_mock()
			self._insert_row(
				"UP-SCOPED",
				manager,
				apply_to_all_doctypes=0,
				applicable_for="Leave Application",
			)
			self._insert_row(
				"UP-COMPANY",
				manager,
				allow="Company",
				for_value="Default Company",
				apply_to_all_doctypes=1,
				applicable_for=None,
			)
			output = self._run_patch()
			self.assertEqual(self._row_names(), ["UP-SCOPED", "UP-COMPANY"])
			self.frappe.db.delete.assert_not_called()
			self.frappe.clear_cache.assert_not_called()
			self.assertIn("removed 0 ", output)

		with self.subTest("hook_delete_clears_user_cache"):
			self.rows.clear()
			self.frappe.db.delete.reset_mock()
			self.frappe.clear_cache.reset_mock()
			blanket = self._insert_row("UP-BLANKET", manager, apply_to_all_doctypes=1, applicable_for=None)
			self._run_hook(blanket)
			self.frappe.clear_cache.assert_called_once_with(user=manager)

	def test_patch_deletes_and_counts_only_blanket_employee_rows(self):
		self.roles_by_user = {
			"hr@example.com": ["BuildSuite HR Manager"],
			"pm@example.com": ["BuildSuite PM"],
			"site@example.com": ["BuildSuite Site Engineer"],
			"admin@example.com": ["BuildSuite Administrator"],
			"foreman@example.com": ["BuildSuite Foreman"],
		}

		self._insert_row("UP-BLANKET-AUTO", "hr@example.com", apply_to_all_doctypes=1, applicable_for=None)
		self._insert_row(
			"UP-BLANKET-EMPTY-APPLICABLE", "pm@example.com", apply_to_all_doctypes=0, applicable_for=""
		)
		self._insert_row(
			"UP-BLANKET-ALL-FLAG",
			"site@example.com",
			apply_to_all_doctypes=1,
			applicable_for="Leave Application",
		)
		self._insert_row(
			"UP-SCOPED-LEAVE",
			"hr@example.com",
			apply_to_all_doctypes=0,
			applicable_for="Leave Application",
		)
		self._insert_row(
			"UP-SCOPED-EMPLOYEE",
			"admin@example.com",
			apply_to_all_doctypes=0,
			applicable_for="Employee",
		)
		self._insert_row(
			"UP-NON-MANAGER", "foreman@example.com", apply_to_all_doctypes=1, applicable_for=None
		)
		self._insert_row(
			"UP-OTHER-ALLOW",
			"hr@example.com",
			allow="Company",
			for_value="Default Company",
			apply_to_all_doctypes=1,
			applicable_for=None,
		)

		output = self._run_patch()

		self.assertEqual(
			self._row_names(),
			["UP-SCOPED-LEAVE", "UP-SCOPED-EMPLOYEE", "UP-NON-MANAGER", "UP-OTHER-ALLOW"],
		)
		deleted_names = [call.args[1]["name"] for call in self.frappe.db.delete.call_args_list]
		self.assertEqual(
			deleted_names,
			["UP-BLANKET-AUTO", "UP-BLANKET-EMPTY-APPLICABLE", "UP-BLANKET-ALL-FLAG"],
		)
		self.frappe.clear_cache.assert_called_once_with()
		self.assertIn("removed 3 ", output)


if __name__ == "__main__":
	unittest.main()
