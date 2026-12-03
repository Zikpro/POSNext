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
	"""Spread an invoice's redeemed points over the customer's earn entries.

	Picks entries the way core redemption (apply_loyalty_points) does: valid
	on the invoice's posting date, earliest expiry first, Sales Invoice
	entries only and never the invoice's own. Unlike core, an entry's spare
	points subtract its earlier redemptions; core adds them, because
	redemption points are stored as negative numbers.

	Returns [(redeem_against, expiry_date, loyalty_program_tier, points)].
	Points no entry has room for go on a final row that expires with the
	latest entry, so they still count against the balance.
	"""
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
	"""Charge loyalty debt to points the customer has, earliest expiry first.

	Each debt row is re-pointed at an unexpired earn entry with room and takes its
	expiry, like core redemption rows; a row bigger than the room is split. Runs after
	a return takes points back and whenever points are earned.
	"""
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
		"""P0-4: book a Desk return of a points-paid sale like a till return.

		Desk "Make Return" carries no loyalty record, so the points share was given back
		twice: as points and as customer credit. Applied once (no record yet); till
		returns are split by submit_invoice and skipped here.
		"""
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
		"""Work out the loyalty amount from the points redeemed; never take it from the request.

		ERPNext (up to at least 16.26) keeps a loyalty_amount already on the invoice
		instead of recalculating it (loyalty_program.validate_loyalty_points), so a request
		saying "1 point = 44.90" was paid in full for one point. The field is read-only only
		on the form; any API call could set it. Here, before ERPNext's totals and loyalty
		checks run, the amount is always points x the programme's conversion factor, rounded
		like the Desk form does, and negative points are refused. ERPNext then checks the
		points balance and that the amount is not more than the invoice total, as before.

		Returns are left alone: their loyalty fields record points restored, not redeemed.
		"""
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

	# ------------------------------------------------------------------
	# Loyalty handling on returns
	#
	# ERPNext reverses loyalty on a return by deleting the ORIGINAL invoice's
	# Loyalty Point Entries and recreating the earned one. Three measured
	# defects are corrected here, all without touching ERPNext core:
	#
	#   1. make_loyalty_point_entry() subtracts the full return grand_total
	#      from a base that already excludes loyalty_amount, so the loyalty
	#      share is counted twice and a spurious negative earn row appears
	#      (measured: -8 on a GBP12 invoice, -40 on a GBP10 one).
	#   2. The redemption row is deleted in full even on a partial return, so
	#      the customer gets back 100% of the points for a 50% return.
	#   3. delete_loyalty_point_entry() throws when the original's earned
	#      points were later redeemed elsewhere, making such a return
	#      impossible.
	#
	# Each return records the points it restored (see
	# pos_next.api.invoices._apply_loyalty_share_to_return). The retained
	# redemption and the recalculated earning are rebuilt from those records,
	# so the loyalty restored always matches the money refunded and the same
	# loyalty value can never be restored twice.
	# ------------------------------------------------------------------

	def make_loyalty_point_entry(self):
		"""Recreate the earned entry using a loyalty-aware returned amount.

		Core computes eligible_amount = (grand_total - loyalty_amount) -
		returned_amount, where returned_amount is the full return grand_total.
		That subtracts the loyalty share twice. The eligible base is the money
		the customer kept: each return gives back its value less the loyalty it
		restored as points.

		Also fixes core's cint(loyalty_amount) bug which truncates fractional
		loyalty amounts (e.g. £3.98 becomes £3), causing earning to be computed
		on an inflated eligible_amount. Uses flt() to preserve decimal precision.
		"""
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
		"""Allow a return even when the earned points were redeemed elsewhere.

		Core throws in that case. Here the dependent redemption rows become
		loyalty debt (P1-2), then are charged to the customer's other unexpired
		points (_pos_next_settle_loyalty_debt). What no points carry stays owed
		instead of expiring with the returned sale's points. Their invoices are
		untouched and no unrelated entry is deleted.

		Only applied while a return is being processed. Plain invoice
		cancellation keeps core's guard untouched.
		"""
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
		"""Restore only the points the returns actually restored.

		delete_loyalty_point_entry() removes the original's redemption row in
		full, which over-restores on a partial return. Compensating rows hold
		back the points no submitted return has restored. They are recomputed
		from scratch on every return submit/cancel, so multiple partial returns
		are cumulative and the operation is idempotent.

		Like core redemption rows, each one is redeemed against an earn entry
		and carries that entry's expiry date. The balance only counts entries
		that have not expired, so a row expiring sooner than the points it
		holds back would hand those points back to the customer.
		"""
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
		"""Core redemption with each earn entry's spare points computed correctly.

		Core takes an entry's spare points as its points minus its earlier
		redemptions, but redemptions are stored as negative points, so it adds
		them and every redemption makes the entry look bigger (17, 34, 68 ...).
		Redemptions pile onto the earliest-expiring entry and, carrying its
		expiry date, leave the balance with it: points already spent come back.
		The rows written are otherwise the same as core's.
		"""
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
		"""P1-1: restored points whose expiry has passed come back as fresh points.

		Deleting an expired redemption row moves no balance, so they would be lost.
		They expire after the programme's Expiry Duration, counted from the return date.
		The entry belongs to the return, so cancelling the return removes it.
		"""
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
		"""Keep every Debtors row of a credit-holding return on the return itself.

		A return with update_outstanding_for_self = 1 holds its own credit (customer
		credit, see credit_sales.split_return_credit). ERPNext books its main Debtors
		row against the return, but make_write_off_gl_entry() always books against
		the original invoice, ignoring that flag. On a return that restores loyalty
		points the write-off is the loyalty share, so the original would show it as
		owed and the return would hold too much credit. Only rows on the customer's
		Debtors account that point at the original are moved; nothing else changes.
		"""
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
