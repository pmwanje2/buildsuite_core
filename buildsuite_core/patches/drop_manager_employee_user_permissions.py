"""Remove blanket self-service Employee User Permissions from roster-managing users.

ERPNext auto-creates a blanket User Permission (allow=Employee, apply_to_all_doctypes=1, no
applicable_for) when a user is linked to their Employee. For a user who manages the roster (an
Employee-write BuildSuite role) that restriction contradicts the permission matrix — it hides every
other employee (empty field-employee list, 403 on read). Single-DocType rows (apply_to_all_doctypes=0
with a named applicable_for) are left untouched. Going forward the User Permission after_insert hook
drops blanket rows; this converges existing sites by removing the blanket ones already there.
"""

import frappe


def execute():
	from buildsuite_core.utils.employee_permissions import (
		is_blanket_employee_permission,
		is_roster_manager,
	)

	rows = frappe.get_all(
		"User Permission",
		filters={"allow": "Employee"},
		fields=["name", "user", "allow", "apply_to_all_doctypes", "applicable_for"],
	)
	removed = 0
	for r in rows:
		if is_blanket_employee_permission(r) and is_roster_manager(r.user):
			frappe.db.delete("User Permission", {"name": r.name})
			removed += 1

	if removed:
		frappe.clear_cache()
	print(f"drop_manager_employee_user_permissions: removed {removed} blanket Employee perms")
