# Copyright (c) 2025, BrainWise and contributors
# For license information, please see license.txt

"""
Sales Invoice Override
Handles wallet payments that require party information for Receivable accounts.

"""

import frappe
from frappe.utils import cint, flt
from erpnext.accounts.doctype.sales_invoice.sales_invoice import SalesInvoice
from erpnext.accounts.utils import get_account_currency


def _find_paid_bundle_row_for_free(si_doc, free_row):
	"""Pick the paid SI item row whose bundle qty should absorb this free bundle's packed items."""
	candidates = []
	for row in si_doc.get("items"):
		if row.name == free_row.name or cint(row.is_free_item):
			continue
		if row.item_code != free_row.item_code:
			continue
		if (row.warehouse or "") != (free_row.warehouse or ""):
			continue
		candidates.append(row)
	if not candidates:
		return None
	free_idx = free_row.idx or 0
	before = [r for r in candidates if (r.idx or 0) < free_idx]
	if before:
		return max(before, key=lambda r: r.idx or 0)
	return candidates[0]


def _find_matching_packed_item_for_merge(si_doc, paid_row, component_item_code, warehouse):
	"""Match a packed item on the paid bundle line; prefer same warehouse."""
	w = warehouse or ""
	matches = []
	for pi in si_doc.get("packed_items"):
		if pi.parent_detail_docname != paid_row.name:
			continue
		if pi.parent_item != paid_row.item_code:
			continue
		if pi.item_code != component_item_code:
			continue
		matches.append(pi)
	if not matches:
		return None
	for pi in matches:
		if (pi.warehouse or "") == w:
			return pi
	return matches[0]


def _get_post_change_gl_entries_setting():
	"""
	Get post_change_gl_entries setting compatible with ERPNext v15 and v16.

	- ERPNext v15: Field is in 'Accounts Settings'
	- ERPNext v16: Field moved to ERPNext's 'POS Settings' (singleton)

	Since pos_next has its own 'POS Settings' doctype (non-singleton) that overrides
	ERPNext's, we read directly from the Singles table for v16 compatibility.

	Returns:
		int: 1 if post_change_gl_entries is enabled, 0 otherwise (default: 0)
	"""
	# Check if field exists in Accounts Settings schema (v15)
	meta = frappe.get_meta("Accounts Settings")
	if meta.has_field("post_change_gl_entries"):
		value = frappe.db.get_single_value("Accounts Settings", "post_change_gl_entries")
		return cint(value) if value is not None else 0

	# For v16, read directly from Singles table using Query Builder to avoid ORM issues
	# ERPNext's POS Settings is a singleton, data stored in Singles table
	Singles = frappe.qb.DocType("Singles")
	result = (
		frappe.qb.from_(Singles)
		.select(Singles.value)
		.where(Singles.doctype == "POS Settings")
		.where(Singles.field == "post_change_gl_entries")
		.limit(1)
		.run()
	)
	return cint(result[0][0]) if result else 0


def _pos_next_allocate_redemption(invoice, points):
	"""Spread redeemed points over the customer's earn entries, earliest expiry first, like core;
	spare points subtract earlier redemptions. Returns [(redeem_against, expiry, tier, points)]."""
	from erpnext.accounts.doctype.loyalty_point_entry.loyalty_point_entry import (
		get_loyalty_point_entries,
		get_redemption_details,
	)

	points = cint(points)
	entries = get_loyalty_point_entries(
		invoice.customer, invoice.loyalty_program, invoice.company, invoice.posting_date
	)
	redeemed = get_redemption_details(invoice.customer, invoice.loyalty_program, invoice.company)

	allocations = []
	for entry in entries:
		if entry.invoice_type != "Sales Invoice" or entry.invoice == invoice.name:
			continue
		spare = cint(entry.loyalty_points + flt(redeemed.get(entry.name)))
		if spare <= 0:
			continue
		taken = min(spare, points)
		allocations.append((entry.name, entry.expiry_date, entry.loyalty_program_tier, taken))
		points -= taken
		if points <= 0:
			return allocations

	if points > 0:
		latest = max((entry.expiry_date for entry in entries), default=invoice.posting_date)
		allocations.append((None, latest, None, points))
	return allocations


# P1-2: expiry of points a return takes back after they were spent, while no earn entry
# carries them (loyalty debt). It never expires: the debt stays until earning pays it.
LOYALTY_DEBT_EXPIRY = "9999-12-31"


def _pos_next_settle_loyalty_debt(customer, loyalty_program, company):
	"""Charge loyalty debt to the customer's unexpired points, earliest expiry first (P1-2)."""
	from erpnext.accounts.doctype.loyalty_point_entry.loyalty_point_entry import (
		get_loyalty_point_entries,
		get_redemption_details,
	)

	debts = frappe.get_all(
		"Loyalty Point Entry",
		filters={
			"customer": customer, "loyalty_program": loyalty_program, "company": company,
			"loyalty_points": ["<", 0], "expiry_date": LOYALTY_DEBT_EXPIRY,
		},
		fields=["name", "loyalty_points"],
		order_by="creation asc",
	)
	if not debts:
		return
	redeemed = get_redemption_details(customer, loyalty_program, company)
	for entry in get_loyalty_point_entries(customer, loyalty_program, company):
		if entry.invoice_type != "Sales Invoice":
			continue
		room = cint(entry.loyalty_points + flt(redeemed.get(entry.name)))
		while room > 0 and debts:
			debt = debts[0]
			owed = -cint(debt.loyalty_points)
			carried = min(owed, room)
			carried_fields = {"redeem_against": entry.name, "expiry_date": entry.expiry_date}
			if carried == owed:
				frappe.db.set_value("Loyalty Point Entry", debt.name, carried_fields, update_modified=False)
				debts.pop(0)
			else:
				debt.loyalty_points = -(owed - carried)
				frappe.db.set_value("Loyalty Point Entry", debt.name, "loyalty_points", debt.loyalty_points, update_modified=False)
				part = frappe.copy_doc(frappe.get_doc("Loyalty Point Entry", debt.name))
				part.update(dict(carried_fields, loyalty_points=-carried))
				part.flags.ignore_permissions = 1
				part.insert()
			room -= carried
		if not debts:
			return


def _expired_redemption_points(invoice_name, on_date):
	"""Points of an invoice's redemption rows already expired on on_date (no balance counts them)."""
	return -cint(
		frappe.db.sql(
			"""select sum(loyalty_points) from `tabLoyalty Point Entry`
			   where invoice = %s and loyalty_points < 0 and expiry_date < %s""",
			(invoice_name, on_date),
		)[0][0]
	)


class CustomSalesInvoice(SalesInvoice):
	"""
	Custom Sales Invoice class that handles wallet payments correctly.

	When a wallet payment is made using a Receivable account, ERPNext requires
	party information in the GL entry. This override adds party_type and party
	for wallet payment methods marked with is_wallet_payment.
	"""

	def validate(self):
		self._pos_next_set_loyalty_amount_from_points()
		super().validate()
		self._pos_next_split_loyalty_on_desk_return()

	def _pos_next_split_loyalty_on_desk_return(self):
		"""P0-4: split a Desk return of a points-paid sale once, like a till return,
		so points aren't given back twice."""
		if (
			not cint(self.get("is_return"))
			or not self.get("return_against")
			or self.get("loyalty_redemption_account")
			or self.flags.get("pos_next_till_return")
			or cint(self.get("is_consolidated"))
		):
			return
		from pos_next.api.invoices import _apply_loyalty_share_to_return

		if _apply_loyalty_share_to_return(self, self.get("pos_profile")):
			self.calculate_taxes_and_totals()

	def _pos_next_set_loyalty_amount_from_points(self):
		"""P0-2: loyalty amount = points x conversion factor, never the amount sent (ERPNext keeps it)."""
		if not cint(self.get("redeem_loyalty_points")) or cint(self.get("is_return")):
			return

		points = flt(self.get("loyalty_points"))
		if points < 0:
			frappe.throw(frappe._("Loyalty points to redeem cannot be negative."))

		program = self.get("loyalty_program") or frappe.db.get_value(
			"Customer", self.customer, "loyalty_program"
		)
		factor = flt(frappe.db.get_value("Loyalty Program", program, "conversion_factor")) if program else 0
		self.loyalty_amount = flt(points * factor, self.precision("loyalty_amount"))

	# Loyalty on returns. Core double-counts the loyalty share in earning, restores all
	# redeemed points on a partial return, and refuses returns whose points were spent.
	# Each return records what it restored (_apply_loyalty_share_to_return); entries are
	# rebuilt from those records.

	def make_loyalty_point_entry(self):
		"""Recreate the earned entry from the money the customer kept (core subtracts the loyalty
		share twice and truncates it with cint)."""
		# Core's version assumes a programme is set, but the return path calls
		# this on the ORIGINAL invoice, which may legitimately have none.
		if not self.loyalty_program:
			return

		from erpnext.accounts.doctype.loyalty_program.loyalty_program import (
			get_loyalty_program_details_with_points,
		)
		from frappe.utils import add_days, getdate

		from pos_next.api.invoices import _loyalty_return_state

		net_of_loyalty = flt(self.grand_total) - flt(self.loyalty_amount)
		eligible_amount = max(0.0, net_of_loyalty - _loyalty_return_state(self).money_returned)

		lp_details = get_loyalty_program_details_with_points(
			self.customer,
			company=self.company,
			current_transaction_amount=net_of_loyalty,
			loyalty_program=self.loyalty_program,
			expiry_date=self.posting_date,
			include_expired_entry=True,
		)
		if not (
			lp_details
			and getdate(lp_details.from_date) <= getdate(self.posting_date)
			and (not lp_details.to_date or getdate(lp_details.to_date) >= getdate(self.posting_date))
		):
			return

		collection_factor = lp_details.collection_factor or 1.0
		points_earned = cint(eligible_amount / collection_factor)

		doc = frappe.get_doc(
			{
				"doctype": "Loyalty Point Entry",
				"company": self.company,
				"loyalty_program": lp_details.loyalty_program,
				"loyalty_program_tier": lp_details.tier_name,
				"customer": self.customer,
				"invoice_type": self.doctype,
				"invoice": self.name,
				"loyalty_points": points_earned,
				"purchase_amount": eligible_amount,
				"expiry_date": add_days(self.posting_date, lp_details.expiry_duration),
				"posting_date": self.posting_date,
			}
		)
		doc.flags.ignore_permissions = 1
		doc.save()
		_pos_next_settle_loyalty_debt(self.customer, self.loyalty_program, self.company)
		self.set_loyalty_program_tier()

	def delete_loyalty_point_entry(self):
		"""Allow a return whose earned points were spent: dependent redemptions become debt (P1-2).
		Only while a return is processed; plain cancellation keeps core's guard."""
		if not frappe.flags.get("pos_next_loyalty_return"):
			return super().delete_loyalty_point_entry()

		own = frappe.get_all(
			"Loyalty Point Entry", filters={"invoice": self.name}, pluck="name"
		)
		if not own:
			return

		for orphan in frappe.get_all("Loyalty Point Entry", filters={"redeem_against": ["in", own]}, pluck="name"):
			frappe.db.set_value(
				"Loyalty Point Entry", orphan,
				{"redeem_against": None, "expiry_date": LOYALTY_DEBT_EXPIRY}, update_modified=False,
			)

		frappe.db.delete("Loyalty Point Entry", {"invoice": self.name})
		_pos_next_settle_loyalty_debt(self.customer, self.loyalty_program, self.company)
		self.set_loyalty_program_tier()

	def _pos_next_sync_retained_redemption(self):
		"""Hold back the points no return has restored, recomputed on every return submit/cancel.
		Each row carries its earn entry's expiry, as core redemption rows do."""
		original = frappe.get_doc("Sales Invoice", self.return_against)
		if not original.loyalty_program:
			return
		if not (cint(original.redeem_loyalty_points) and cint(original.loyalty_points)):
			return

		# The rows are keyed to the ORIGINAL invoice, not to a return, so that
		# core's delete_loyalty_point_entry() clears it at the start of every
		# return submit/cancel cycle. That makes this naturally idempotent and
		# keeps it correct when the only return is later cancelled.
		from pos_next.api.invoices import _loyalty_return_state

		state = _loyalty_return_state(original)
		retained = state.points - state.restored_points
		if retained <= 0:
			return

		frappe.db.delete(
			"Loyalty Point Entry", {"invoice": original.name, "loyalty_points": ["<", 0]}
		)

		for redeem_against, expiry_date, _tier, points in _pos_next_allocate_redemption(original, retained):
			doc = frappe.get_doc(
				{
					"doctype": "Loyalty Point Entry",
					"company": original.company,
					"loyalty_program": original.loyalty_program,
					"customer": original.customer,
					"invoice_type": "Sales Invoice",
					"invoice": original.name,
					"redeem_against": redeem_against,
					"loyalty_points": -points,
					"purchase_amount": 0,
					"expiry_date": expiry_date,
					"posting_date": original.posting_date,
				}
			)
			doc.flags.ignore_permissions = 1
			doc.save()

	def apply_loyalty_points(self):
		"""Core redemption, except earlier (negative) redemptions reduce spare points, not add."""
		for redeem_against, expiry_date, tier, points in _pos_next_allocate_redemption(
			self, self.loyalty_points
		):
			doc = frappe.get_doc(
				{
					"doctype": "Loyalty Point Entry",
					"company": self.company,
					"loyalty_program": self.loyalty_program,
					"loyalty_program_tier": tier,
					"customer": self.customer,
					"invoice_type": self.doctype,
					"invoice": self.name,
					"redeem_against": redeem_against,
					"loyalty_points": -points,
					"purchase_amount": self.grand_total,
					"expiry_date": expiry_date,
					"posting_date": self.posting_date,
				}
			)
			doc.flags.ignore_permissions = 1
			doc.save()

	def _pos_next_is_loyalty_return(self):
		return bool(
			self.is_return and self.return_against and not self.is_consolidated and self.loyalty_program
		)

	def on_submit(self):
		is_loyalty_return = self._pos_next_is_loyalty_return()
		if is_loyalty_return:
			frappe.flags.pos_next_loyalty_return = self.name
			expired_before = _expired_redemption_points(self.return_against, self.posting_date)
		try:
			super().on_submit()
		finally:
			if is_loyalty_return:
				frappe.flags.pos_next_loyalty_return = None
		if is_loyalty_return:
			self._pos_next_sync_retained_redemption()
			self._pos_next_reissue_expired_points(
				expired_before - _expired_redemption_points(self.return_against, self.posting_date)
			)

	def _pos_next_reissue_expired_points(self, points):
		"""P1-1: expired restored points come back as fresh points, expiring from the return date."""
		if points <= 0:
			return
		from frappe.utils import add_days

		duration = cint(frappe.db.get_value("Loyalty Program", self.loyalty_program, "expiry_duration"))
		doc = frappe.get_doc({
			"doctype": "Loyalty Point Entry",
			"company": self.company,
			"loyalty_program": self.loyalty_program,
			"loyalty_program_tier": frappe.db.get_value("Customer", self.customer, "loyalty_program_tier"),
			"customer": self.customer,
			"invoice_type": "Sales Invoice",
			"invoice": self.name,
			"loyalty_points": points,
			"purchase_amount": 0,
			"posting_date": self.posting_date,
			"expiry_date": add_days(self.posting_date, duration),
			"discretionary_reason": f"Restored by return {self.name}: the points spent had expired",
		})
		doc.flags.ignore_permissions = 1
		doc.insert()

	def on_cancel(self):
		is_loyalty_return = self._pos_next_is_loyalty_return()
		if is_loyalty_return:
			frappe.flags.pos_next_loyalty_return = self.name
		try:
			super().on_cancel()
			if is_loyalty_return:
				# Points re-issued by this return (P1-1) go with it.
				self.delete_loyalty_point_entry()
		finally:
			if is_loyalty_return:
				frappe.flags.pos_next_loyalty_return = None
		if is_loyalty_return:
			self._pos_next_sync_retained_redemption()
			# The original earns its points again, so its loyalty wallet credit
			# (if points were ever converted) is brought back in line too.
			from pos_next.pos_next.doctype.wallet_transaction.wallet_transaction import (
				sync_loyalty_wallet_credit,
			)

			sync_loyalty_wallet_credit(self.return_against)

	def get_gl_entries(self, inventory_account_map=None):
		"""Keep a credit-holding return's Debtors rows on the return; core books the loyalty write-off
		against the original."""
		gl_entries = super().get_gl_entries(inventory_account_map)
		if self.is_return and self.return_against and cint(self.update_outstanding_for_self):
			for entry in gl_entries:
				if (
					entry.get("account") == self.debit_to
					and entry.get("party") == self.customer
					and entry.get("against_voucher") == self.return_against
				):
					entry["against_voucher"] = self.name
		return gl_entries

	def make_pos_gl_entries(self, gl_entries):
		"""
		Override to add party information for wallet payment accounts.

		The standard ERPNext implementation doesn't set party_type/party for
		payment mode accounts, which causes validation errors for Receivable
		accounts (like wallet accounts).
		"""
		if cint(self.is_pos):
			skip_change_gl_entries = not _get_post_change_gl_entries_setting()

			for payment_mode in self.payments:
				if skip_change_gl_entries and payment_mode.account == self.account_for_change_amount:
					payment_mode.base_amount -= flt(self.change_amount)

				if payment_mode.amount:
					# POS, make payment entries
					# Credit entry to debit_to (customer receivable)
					gl_entries.append(
						self.get_gl_dict(
							{
								"account": self.debit_to,
								"party_type": "Customer",
								"party": self.customer,
								"against": payment_mode.account,
								"credit": payment_mode.base_amount,
								"credit_in_account_currency": payment_mode.base_amount
								if self.party_account_currency == self.company_currency
								else payment_mode.amount,
								"against_voucher": self.return_against
								if cint(self.is_return) and self.return_against
								else self.name,
								"against_voucher_type": self.doctype,
								"cost_center": self.cost_center,
							},
							self.party_account_currency,
							item=self,
						)
					)

					# Debit entry to payment mode account
					payment_mode_account_currency = get_account_currency(payment_mode.account)

					# Get party info for wallet payments
					party_type, party = self.get_party_and_party_type_for_pos_gl_entry(
						payment_mode.mode_of_payment, payment_mode.account
					)

					gl_entries.append(
						self.get_gl_dict(
							{
								"account": payment_mode.account,
								"party_type": party_type,
								"party": party,
								"against": self.customer,
								"debit": payment_mode.base_amount,
								"debit_in_account_currency": payment_mode.base_amount
								if payment_mode_account_currency == self.company_currency
								else payment_mode.amount,
								"cost_center": self.cost_center,
							},
							payment_mode_account_currency,
							item=self,
						)
					)

			if not skip_change_gl_entries:
				if hasattr(self, "get_gle_for_change_amount"):
					# ERPNext v16+: Method renamed and returns a list of GL entries
					# that needs to be extended to the main gl_entries list
					gl_entries.extend(self.get_gle_for_change_amount())
				else:
					# ERPNext v15: Method takes gl_entries as parameter
					# and appends change amount entries directly to it
					self.make_gle_for_change_amount(gl_entries)

	def validate_pos_paid_amount(self):
		"""
		Allow pure customer-credit POS sales to submit without a payment row.

		POSNext redeems customer credit after submit through Journal Entries /
		Payment Entry allocation, so there is no real Mode of Payment row to send.
		Only bypass the core POS payment-row check when submit_invoice has explicitly
		marked the document for customer-credit redemption.
		"""
		if getattr(self.flags, "pos_next_redeemed_customer_credit", 0):
			if len(self.payments) == 0 and cint(self.is_pos) and flt(self.grand_total) > 0:
				return

		super().validate_pos_paid_amount()

	def get_party_and_party_type_for_pos_gl_entry(self, mode_of_payment, account):
		"""
		Get party type and party for wallet payment GL entries.

		For wallet payments (Mode of Payment with is_wallet_payment=1),
		returns Customer as party_type and the invoice customer as party.
		For regular payments, returns empty strings.
		"""
		is_wallet_mode_of_payment = frappe.db.get_value(
			"Mode of Payment", mode_of_payment, "is_wallet_payment"
		)

		party_type, party = "", ""
		if is_wallet_mode_of_payment:
			party_type, party = "Customer", self.customer

		return party_type, party

	def update_packing_list(self):
		super().update_packing_list()
		self._combine_packed_qty_for_free_product_bundles()
		self._set_use_serial_batch_fields_on_packed_items()

	def _set_use_serial_batch_fields_on_packed_items(self):
		"""
		Force packed_items for batch/serial-tracked Items to use legacy fields path.

		ERPNext's auto-SBB creation during SLE.on_submit fails to link the bundle
		because SBB.voucher_detail_no gets remapped to the parent SI Item row name
		(set_serial_and_batch_values) while validation expects either a matching SLE
		or a Packed Item with that name. Routing through use_serial_batch_fields=1
		bypasses the broken auto-creation for the row.
		"""
		if not self.get("packed_items"):
			return
		for pi in self.get("packed_items"):
			if pi.get("serial_and_batch_bundle"):
				continue
			tracking = frappe.get_cached_value(
				"Item",
				pi.item_code,
				["has_batch_no", "has_serial_no"],
				as_dict=True,
			)
			if not tracking:
				continue
			if tracking.has_batch_no or tracking.has_serial_no:
				pi.use_serial_batch_fields = 1

	def _combine_packed_qty_for_free_product_bundles(self):
		"""
		Merge packed_items from free bundle lines into the matching paid bundle line.

		ERPNext builds packed rows per Sales Invoice Item row. For BOGO / pricing-rule
		free rows, the same product bundle often appears twice (paid + is_free_item).
		That duplicates component rows. Stock and picking should follow total bundle
		qty on one set of packed lines tied to the paid row.
		"""
		if self.is_return or not self.get("packed_items"):
			return

		free_bundle_rows = [
			row
			for row in self.get("items")
			if row.item_code and cint(row.is_free_item) and self.has_product_bundle(row.item_code)
		]
		if not free_bundle_rows:
			return

		for free_row in free_bundle_rows:
			paid_row = _find_paid_bundle_row_for_free(self, free_row)
			if not paid_row:
				continue

			to_remove = []
			for pi in list(self.get("packed_items")):
				if pi.parent_detail_docname != free_row.name or pi.parent_item != free_row.item_code:
					continue
				tgt = _find_matching_packed_item_for_merge(self, paid_row, pi.item_code, pi.warehouse)
				if tgt:
					prec = tgt.precision("qty")
					tgt.qty = flt(flt(tgt.qty) + flt(pi.qty), prec)
					to_remove.append(pi)

			for pi in to_remove:
				self.remove(pi)
