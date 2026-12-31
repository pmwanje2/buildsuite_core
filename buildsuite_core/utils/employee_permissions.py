# Copyright (c) 2026, Infraholic Innovations Pvt. Ltd and contributors
# For license information, please see license.txt

"""Keep roster-managing users out of ERPNext's blanket self-service Employee restriction.

When a User is linked to an Employee (``user_id`` set), ERPNext auto-creates a blanket User
Permission (``allow=Employee``, ``for_value=<that employee>``, ``apply_to_all_doctypes=1``, no
``applicable_for``) so a regular employee only ever sees their own record across all DocTypes. For
a user who manages the roster (holds a BuildSuite Employee-write role: HR Manager / PM / Site
Engineer / Administrator), that blanket restriction directly contradicts the permission matrix — it
stops them reading or listing other employees, so the field-employee list comes back empty and
opening any other worker 403s.

We drop only blanket Employee User Permissions for those users, so their Employee access matches the
matrix. Frappe's ``get_user_permissions`` reads only ``applicable_for``, so a row without
``applicable_for`` acts as blanket even when ``apply_to_all_doctypes`` is unchecked. Single-DocType
rows (``apply_to_all_doctypes=0`` with a named ``applicable_for``) and User Permissions for any
other ``allow`` DocType are left untouched.
"""

import frappe

from buildsuite_core.permissions.setup import EMPLOYEE_WRITE_ROLE_PERMS

# Holders of these roles manage the employee roster — the blanket self-service restriction must not apply.
ROSTER_ROLES = frozenset(EMPLOYEE_WRITE_ROLE_PERMS)


def _field(perm, name: str):
	return perm.get(name) if hasattr(perm, "get") else getattr(perm, name, None)


def is_blanket_employee_permission(perm) -> bool:
	"""Return True when a User Permission is a blanket Employee restriction.

	A row is blanket when ``allow == "Employee"`` and either ``apply_to_all_doctypes`` is set or
	``applicable_for`` names no DocType (Frappe treats an empty ``applicable_for`` as applying to
	all DocTypes regardless of ``apply_to_all_doctypes``).
	"""
	if _field(perm, "allow") != "Employee":
		return False
	apply_to_all = _field(perm, "apply_to_all_doctypes")
	if isinstance(apply_to_all, str):
		applies_to_all = apply_to_all.strip().lower() not in ("", "0", "false")
	else:
		applies_to_all = bool(apply_to_all)
	applicable_for = _field(perm, "applicable_for")
	names_doctype = isinstance(applicable_for, str) and bool(applicable_for.strip())
	return applies_to_all or not names_doctype


def is_roster_manager(user: str) -> bool:
	return bool(user and ROSTER_ROLES & set(frappe.get_roles(user)))


def drop_self_service_for_managers(doc, method=None):
	"""User Permission ``after_insert`` hook — remove a blanket Employee permission the moment it is
	created for a roster-managing user, leaving DocType-scoped rows intact."""
	user = _field(doc, "user")
	if not user or not is_blanket_employee_permission(doc):
		return
	if is_roster_manager(user):
		frappe.db.delete("User Permission", {"name": _field(doc, "name")})
		frappe.clear_cache(user=user)
