"""
POS Next Customer API
Handles customer search, creation, and management for POS operations
"""

import frappe
from frappe import _


@frappe.whitelist()
def get_customers(search_term="", pos_profile=None, limit=20, modified_since=None):
	"""
	Search customers for inline customer selection in POS.

	Args:
	    search_term (str): Search query (name, mobile, or customer ID)
	    pos_profile (str): POS Profile to filter by customer group
	    limit (int): Maximum number of results to return
	    modified_since (str): Fetch customers modified after this timestamp (ISO format)

	Returns:
	    list: List of customer dictionaries with name, customer_name, mobile_no, email_id, disabled
	"""
	try:
		frappe.logger().debug(
			f"get_customers called with search_term={search_term}, pos_profile={pos_profile}, limit={limit}, modified_since={modified_since}"
		)

		filters = {}
		or_filters = []

		# Filter by POS Profile customer group if specified
		if pos_profile:
			frappe.logger().debug(f"Loading POS Profile: {pos_profile}")
			profile_doc = frappe.get_cached_doc("POS Profile", pos_profile)
			# Check if customer_group field exists (it may not exist in all versions)
			if hasattr(profile_doc, "customer_group") and profile_doc.customer_group:
				filters["customer_group"] = profile_doc.customer_group
				frappe.logger().debug(f"Filtering by customer_group: {profile_doc.customer_group}")

		if modified_since:
			# Delta sync: include disabled customers so frontend can purge them
			filters["modified"] = [">=", modified_since]
		else:
			# Full fetch: only active customers
			filters["disabled"] = 0

		search_term = (search_term or "").strip()
		if search_term:
			like_term = f"%{search_term}%"
			or_filters = [
				["Customer", "name", "like", like_term],
				["Customer", "customer_name", "like", like_term],
				["Customer", "mobile_no", "like", like_term],
				["Customer", "email_id", "like", like_term],
			]

		customer_limit = limit if limit not in (None, 0) else frappe.db.count("Customer", filters)
		result = frappe.get_all(
			"Customer",
			filters=filters,
			or_filters=or_filters or None,
			fields=["name", "customer_name", "mobile_no", "email_id", "disabled"],
			limit=customer_limit,
			order_by="customer_name asc",
		)
		frappe.logger().debug(f"get_customers returned {len(result)} customers")
		return result
	except Exception as e:
		frappe.logger().error(f"Error in get_customers: {str(e)}")
		frappe.logger().error(frappe.get_traceback())
		frappe.throw(_("Error fetching customers: {0}").format(str(e)))


def _is_leaf_customer_group(name):
	"""True when the Customer Group exists and is not a group node."""
	if not name:
		return False
	return frappe.db.get_value("Customer Group", name, "is_group") == 0


def _territory_exists(name):
	"""True when the Territory record exists.

	Unlike Customer Group this deliberately allows group nodes: "All
	Territories" is a group node and is ERPNext's conventional territory for a
	customer, so restricting to leaves would silently relocate customers.
	"""
	if not name:
		return False
	return bool(frappe.db.exists("Territory", name))


def _resolve_customer_group(customer_group=None):
	"""Resolve a Customer Group that actually exists on this site.

	Order: the value supplied by the caller, then Selling Settings' default,
	then the first non-group record in tree order. Nothing is hardcoded, so a
	site without "Individual" no longer fails with a LinkValidationError.
	"""
	candidates = [
		customer_group,
		frappe.db.get_single_value("Selling Settings", "customer_group"),
	]
	for name in candidates:
		if _is_leaf_customer_group(name):
			return name

	# "lft asc" is required. frappe.db.get_value treats a bare column name as
	# DESCENDING, which returns the LAST group in tree order (e.g. "Government"
	# instead of "Individual") - verified on this Frappe version.
	leaf = frappe.db.get_value("Customer Group", {"is_group": 0}, "name", order_by="lft asc")
	if leaf:
		return leaf

	frappe.throw(
		_("No usable Customer Group found. Please create a Customer Group, or set a "
		  "Default Customer Group in Selling Settings.")
	)


def _resolve_territory(territory=None):
	"""Resolve a Territory that actually exists on this site.

	Order: the value supplied by the caller, then Selling Settings' default,
	then "All Territories" when present, then the first record in tree order.
	Returns None when the site has no Territory at all; Customer.territory is
	not mandatory, so ERPNext handles that case itself.
	"""
	candidates = [
		territory,
		frappe.db.get_single_value("Selling Settings", "territory"),
		"All Territories",
	]
	for name in candidates:
		if _territory_exists(name):
			return name

	# See the ordering note in _resolve_customer_group().
	return frappe.db.get_value("Territory", {}, "name", order_by="lft asc") or None


@frappe.whitelist()
def create_customer(
	customer_name,
	mobile_no=None,
	email_id=None,
	customer_group=None,
	territory=None,
	company=None,
	pos_profile=None,
):
	"""
	Create a new customer from POS.

	Args:
	    customer_name (str): Customer name (required)
	    mobile_no (str): Mobile number (optional)
	    email_id (str): Email address (optional)
	    customer_group (str): Customer group (optional; resolved from site config when omitted)
	    territory (str): Territory (optional; resolved from site config when omitted)
	    company (str): Company (optional, used to auto-assign loyalty program)
	    pos_profile (str): POS Profile (optional, preferred for context-aware loyalty assignment)

	Returns:
	    dict: Created customer document
	"""
	# Check if user has permission to create customers
	if not frappe.has_permission("Customer", "create"):
		frappe.throw(_("You don't have permission to create customers"), frappe.PermissionError)

	if not customer_name:
		frappe.throw(_("Customer name is required"))

	loyalty_program = get_default_loyalty_program_from_settings(
		company=company,
		pos_profile=pos_profile,
	)

	customer = frappe.get_doc(
		{
			"doctype": "Customer",
			"customer_name": customer_name,
			"customer_type": "Individual",
			"customer_group": _resolve_customer_group(customer_group),
			"territory": _resolve_territory(territory),
			"mobile_no": mobile_no or "",
			"email_id": email_id or "",
			"loyalty_program": loyalty_program,
		}
	)

	frappe.flags.pos_next_customer_company = company
	frappe.flags.pos_next_customer_pos_profile = pos_profile
	try:
		customer.insert()
	finally:
		frappe.flags.pos_next_customer_company = None
		frappe.flags.pos_next_customer_pos_profile = None

	return customer.as_dict()


def get_default_loyalty_program(company):
	"""
	Get the default loyalty program for a company.
	Prefers programs with auto_opt_in enabled.

	Args:
	    company (str): Company name

	Returns:
	    str: Loyalty program name or None
	"""
	# First try to find a loyalty program with auto_opt_in for the company
	loyalty_program = frappe.db.get_value("Loyalty Program", {"company": company, "auto_opt_in": 1}, "name")

	if loyalty_program:
		return loyalty_program

	# Fallback: any loyalty program for the company
	loyalty_program = frappe.db.get_value("Loyalty Program", {"company": company}, "name")

	return loyalty_program


def auto_assign_loyalty_program(doc, method=None):
	"""
	Auto-assign loyalty program to newly created customers.
	Called as after_insert hook on Customer doctype.

	Uses the default_loyalty_program from POS Settings.
	If no loyalty program is configured in POS Settings, no auto-assignment occurs.

	Args:
	    doc: Customer document
	    method: Hook method name (not used)
	"""
	# Skip if customer already has a loyalty program
	if doc.loyalty_program:
		return

	company, pos_profile = _get_customer_assignment_context()
	loyalty_program = get_default_loyalty_program_from_settings(
		company=company,
		pos_profile=pos_profile,
	)

	if loyalty_program:
		# Use db_set to avoid triggering validate hooks again
		doc.db_set("loyalty_program", loyalty_program, update_modified=False)
		frappe.logger().info(f"Auto-assigned loyalty program '{loyalty_program}' to customer '{doc.name}'")


def _get_customer_assignment_context():
	"""Get company/profile context for customer auto-assignment from the current request."""
	company = getattr(frappe.flags, "pos_next_customer_company", None)
	pos_profile = getattr(frappe.flags, "pos_next_customer_pos_profile", None)

	form_dict = getattr(frappe.local, "form_dict", None)
	if form_dict:
		company = company or form_dict.get("company")
		pos_profile = pos_profile or form_dict.get("pos_profile")

	return company, pos_profile


def get_default_loyalty_program_from_settings(company=None, pos_profile=None):
	"""
	Get the default loyalty program from POS Settings using explicit context.
	Returns a program only when the company/profile context is clear enough to avoid
	assigning the wrong loyalty program.

	Returns:
	    str: Loyalty program name or None if not configured
	"""
	if pos_profile:
		pos_settings = frappe.db.get_value(
			"POS Settings",
			{"enabled": 1, "pos_profile": pos_profile},
			"default_loyalty_program",
		)
		return pos_settings or None

	if not company:
		return None

	pos_settings = frappe.get_all(
		"POS Settings",
		filters={"enabled": 1, "default_loyalty_program": ["is", "set"]},
		fields=["pos_profile", "default_loyalty_program"],
		order_by="modified desc",
	)

	company_programs = []
	for row in pos_settings:
		profile_company = frappe.get_cached_value("POS Profile", row.pos_profile, "company")
		if profile_company == company:
			company_programs.append(row.default_loyalty_program)

	unique_programs = list(dict.fromkeys(program for program in company_programs if program))
	if len(unique_programs) == 1:
		return unique_programs[0]

	return None


@frappe.whitelist()
def update_customer(customer, customer_name=None, mobile_no=None, email_id=None, customer_group=None, territory=None):
	"""Update a customer from the till: only the fields given are changed (P0-1).

	The till used to save every field through frappe.client.set_value, sending blank
	group and territory (the edit form never had them), which wiped them. Here:
	* a field that is not given, or is blank, is left as it is: the till cannot blank a
	  customer's name, group, territory, mobile or email by accident;
	* group and territory must exist (group must not be a group node);
	* mobile and email go to the customer's primary Contact when there is one, because
	  Customer.mobile_no / email_id are fetched from that Contact on every save, so
	  writing them on the Customer alone would be thrown away. Without a contact they
	  are set on the Customer, and ERPNext creates the contact.

	Returns the customer's name, customer_name, mobile_no, email_id, customer_group and
	territory after the update.
	"""
	if not customer or not frappe.db.exists("Customer", customer):
		frappe.throw(_("Customer {0} not found").format(customer))
	if not frappe.has_permission("Customer", "write", customer):
		frappe.throw(_("You don't have permission to edit customer {0}").format(customer), frappe.PermissionError)

	doc = frappe.get_doc("Customer", customer)
	customer_name = (customer_name or "").strip()
	mobile_no = (mobile_no or "").strip()
	email_id = (email_id or "").strip()

	if customer_name:
		doc.customer_name = customer_name
	if customer_group:
		if not _is_leaf_customer_group(customer_group):
			frappe.throw(_("Customer Group {0} does not exist or is a group").format(customer_group))
		doc.customer_group = customer_group
	if territory:
		if not _territory_exists(territory):
			frappe.throw(_("Territory {0} does not exist").format(territory))
		doc.territory = territory

	contact_name = doc.get("customer_primary_contact")
	if contact_name and (mobile_no or email_id):
		# Saved with the user's own permission (no elevation): Sales User may edit
		# contacts, a user with only POSNext Cashier may not.
		if not frappe.has_permission("Contact", "write", contact_name):
			frappe.throw(
				_("You don't have permission to change this customer's mobile or email (contact {0}).").format(
					contact_name
				),
				frappe.PermissionError,
			)
		contact = frappe.get_doc("Contact", contact_name)
		if mobile_no:
			_set_primary_contact_value(contact, "phone_nos", "phone", mobile_no, "is_primary_mobile_no")
		if email_id:
			_set_primary_contact_value(contact, "email_ids", "email_id", email_id, "is_primary")
		contact.save()
	else:
		if mobile_no:
			doc.mobile_no = mobile_no
		if email_id:
			doc.email_id = email_id

	doc.save()
	return frappe.db.get_value(
		"Customer",
		doc.name,
		["name", "customer_name", "mobile_no", "email_id", "customer_group", "territory"],
		as_dict=True,
	)


def _set_primary_contact_value(contact, table, field, value, primary_flag):
	"""Make `value` the contact's primary phone/email, adding it if it is new."""
	rows = contact.get(table) or []
	match = next((row for row in rows if (row.get(field) or "").strip() == value), None)
	if not match:
		match = contact.append(table, {field: value})
	for row in contact.get(table):
		row.set(primary_flag, 1 if row is match else 0)


@frappe.whitelist()
def get_customer_details(customer):
	"""
	Get detailed customer information.

	Args:
	    customer (str): Customer ID

	Returns:
	    dict: Customer details
	"""
	if not customer:
		frappe.throw(_("Customer is required"))

	return frappe.get_cached_doc("Customer", customer).as_dict()
