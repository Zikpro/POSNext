# Copyright (c) 2026, BrainWise and contributors
# For license information, please see license.txt

"""CustomSalesInvoice: the loyalty amount is worked out from the points (P0-2).

ERPNext (up to at least 16.26) keeps a loyalty_amount already on the invoice, so a
request saying "1 point = 44.90" was paid in full for one point. These tests submit real
Sales Invoices as a user holding only POSNext Cashier, through ERPNext's document API
and through POSNext's submit_invoice, and read the real Loyalty Point Entry and GL Entry
rows. Every test is rolled back to a savepoint.
"""

import json
from unittest.mock import patch

import frappe
from frappe.utils import add_days, nowdate

from pos_next.api.test_role_rules import RoleRulesTestCase, make_user

CASHIER_ROLE = "POSNext Cashier"
CONVERSION = 0.01  # 1 point = 0.01


class LoyaltyRedemptionTestCase(RoleRulesTestCase):
	def setUp(self):
		super().setUp()
		self.company = frappe.db.get_value("Company", {}, "name")
		self.cost_center = frappe.get_cached_value("Company", self.company, "cost_center")
		expense = frappe.db.get_value(
			"Account", {"company": self.company, "root_type": "Expense", "is_group": 0}, "name"
		)
		self.program = frappe.get_doc({
			"doctype": "Loyalty Program", "loyalty_program_name": "_Test P0-2 Loyalty", "company": self.company,
			"from_date": add_days(nowdate(), -1), "loyalty_program_type": "Single Tier Program",
			"conversion_factor": CONVERSION, "expiry_duration": 30, "expense_account": expense,
			"cost_center": self.cost_center,
			"collection_rules": [{"tier_name": "Base", "collection_factor": 1, "min_spent": 0}],
		}).insert(ignore_permissions=True).name
		self.customer = frappe.get_doc({
			"doctype": "Customer", "customer_name": "_Test P0-2 Customer", "customer_type": "Individual",
			"customer_group": frappe.db.get_value("Customer Group", {"is_group": 0}, "name"),
			"territory": frappe.db.get_value("Territory", {"is_group": 0}, "name"),
			"loyalty_program": self.program,
		}).insert(ignore_permissions=True).name
		frappe.get_doc({
			"doctype": "Loyalty Point Entry", "company": self.company, "loyalty_program": self.program,
			"loyalty_program_tier": "Base", "customer": self.customer, "invoice_type": "Sales Invoice",
			"loyalty_points": 10000, "purchase_amount": 0, "posting_date": add_days(nowdate(), -1),
			"expiry_date": add_days(nowdate(), 30),
		}).insert(ignore_permissions=True)
		self.item = frappe.get_doc({
			"doctype": "Item", "item_code": "_Test P0-2 Item", "item_name": "_Test P0-2 Item",
			"item_group": frappe.db.get_value("Item Group", {"is_group": 0}, "name"),
			"stock_uom": "Nos", "is_stock_item": 0, "is_sales_item": 1,
		}).insert(ignore_permissions=True).name
		self.cashier = make_user("pos-p02-cashier@example.com", CASHIER_ROLE)

	def invoice(self, **values):
		"""A plain Sales Invoice for 44.90 (ERPNext's document API, as the cashier)."""
		doc = {
			"doctype": "Sales Invoice", "customer": self.customer, "company": self.company,
			"is_pos": 0, "update_stock": 0, "disable_rounded_total": 1, "cost_center": self.cost_center,
			"items": [{"item_code": self.item, "qty": 1, "uom": "Nos", "rate": 44.90, "cost_center": self.cost_center}],
			"redeem_loyalty_points": 1, "loyalty_redemption_cost_center": self.cost_center,
		}
		doc.update(values)
		frappe.set_user(self.cashier)
		try:
			si = frappe.get_doc(doc)
			si.insert()
			si.submit()
			return si
		finally:
			frappe.set_user("Administrator")

	def points_used(self, invoice_name):
		return -sum(
			e.loyalty_points
			for e in frappe.get_all(
				"Loyalty Point Entry", filters={"invoice": invoice_name}, fields=["loyalty_points"]
			)
			if e.loyalty_points < 0
		)

	def loyalty_expense(self, invoice_name):
		account = frappe.db.get_value("Loyalty Program", self.program, "expense_account")
		return sum(
			g.debit
			for g in frappe.get_all(
				"GL Entry", filters={"voucher_no": invoice_name, "account": account, "is_cancelled": 0},
				fields=["debit"],
			)
		)


class TestLoyaltyAmountFromPoints(LoyaltyRedemptionTestCase):
	def test_a_forged_amount_is_replaced_by_points_times_the_factor(self):
		# The attack: 1 point, but the request says it is worth 44.90.
		si = self.invoice(loyalty_points=1, loyalty_amount=44.90)
		self.assertEqual(si.loyalty_amount, 0.01)
		self.assertEqual(si.outstanding_amount, 44.89)  # the rest is still owed
		self.assertEqual(si.status, "Partly Paid")  # only 0.01 was paid, by the point
		self.assertEqual(self.points_used(si.name), 1)
		self.assertEqual(self.loyalty_expense(si.name), 0.01)  # not 44.90

	def test_points_with_no_amount_get_the_right_amount(self):
		# How the till and the Desk form send it: points only.
		si = self.invoice(loyalty_points=449)
		self.assertEqual(si.loyalty_amount, 4.49)
		self.assertEqual(si.outstanding_amount, 40.41)
		self.assertEqual(self.points_used(si.name), 449)

	def test_a_correct_amount_is_unchanged(self):
		si = self.invoice(loyalty_points=4490, loyalty_amount=44.90)
		self.assertEqual(si.loyalty_amount, 44.90)
		self.assertEqual(si.outstanding_amount, 0)
		self.assertEqual(si.status, "Paid")

	def test_negative_points_are_refused(self):
		with self.assertRaisesRegex(frappe.ValidationError, "cannot be negative"):
			self.invoice(loyalty_points=-100, loyalty_amount=0)

	def test_more_value_than_the_total_is_refused_using_the_real_amount(self):
		# 5000 points = 50.00 > 44.90: ERPNext's own check now sees the real amount.
		with self.assertRaisesRegex(frappe.ValidationError, "more value than the Total"):
			self.invoice(loyalty_points=5000, loyalty_amount=1)


class TestLoyaltyAmountThroughSubmitInvoice(LoyaltyRedemptionTestCase):
	"""The same attack through POSNext's own endpoint, as the till would call it."""

	def setUp(self):
		super().setUp()
		patcher = patch("frappe.log_error")  # submit_invoice logs before re-raising
		patcher.start()
		self.addCleanup(patcher.stop)
		self.profile = None
		for name in frappe.get_all("POS Profile", filters={"disabled": 0, "company": self.company}, pluck="name"):
			mop = frappe.db.get_value("POS Payment Method", {"parent": name, "default": 1}, "mode_of_payment")
			if mop:
				self.profile, self.mop = name, mop
				break
		if not self.profile:
			self.skipTest("No POS Profile with a default payment method for this company")

	def test_a_forged_amount_through_submit_invoice_is_replaced(self):
		from pos_next.api.invoices import submit_invoice

		payload = {
			"doctype": "Sales Invoice", "is_pos": 1, "pos_profile": self.profile, "company": self.company,
			"customer": self.customer, "posting_date": nowdate(),
			"items": [{"item_code": self.item, "qty": 1, "uom": "Nos", "price_list_rate": 44.90, "rate": 44.90}],
			"redeem_loyalty_points": 1, "loyalty_points": 1, "loyalty_amount": 44.90,  # forged
			"payments": [{"mode_of_payment": self.mop, "amount": 44.89}],  # pays the real rest
		}
		frappe.set_user(self.cashier)
		try:
			result = submit_invoice(invoice=payload, data={})
		finally:
			frappe.set_user("Administrator")
		si = frappe.get_doc("Sales Invoice", result["name"])
		self.assertEqual(si.loyalty_amount, 0.01)
		self.assertEqual(self.points_used(si.name), 1)
		self.assertEqual(self.loyalty_expense(si.name), 0.01)


class TestDeskReturnOfPointsPaidSale(TestLoyaltyAmountThroughSubmitInvoice):
	"""P0-4: a return of a points-paid sale gives the points share back once."""

	def points_paid_sale(self):
		from pos_next.api.invoices import submit_invoice

		frappe.set_user(self.cashier)
		try:
			return submit_invoice(invoice={
				"doctype": "Sales Invoice", "is_pos": 1, "pos_profile": self.profile, "company": self.company,
				"customer": self.customer, "posting_date": nowdate(),
				"items": [{"item_code": self.item, "qty": 1, "uom": "Nos", "price_list_rate": 44.90, "rate": 44.90}],
				"redeem_loyalty_points": 1, "loyalty_points": 398,  # 3.98
				"payments": [{"mode_of_payment": self.mop, "amount": 40.92}],
			}, data={})["name"]
		finally:
			frappe.set_user("Administrator")

	def test_desk_make_return_gives_points_back_not_also_credit(self):
		from erpnext.accounts.doctype.sales_invoice.sales_invoice import make_sales_return

		ret = make_sales_return(self.points_paid_sale())
		ret.insert()
		ret.submit()
		self.assertEqual(ret.outstanding_amount, 0)  # no customer credit on top of the points
		self.assertEqual((ret.write_off_amount, ret.loyalty_points), (-3.98, -398))

	def test_a_till_return_is_split_once(self):
		from pos_next.api.invoices import prepare_return_invoice, submit_invoice

		sale = self.points_paid_sale()
		frappe.set_user(self.cashier)
		try:
			ret = json.loads(frappe.as_json(prepare_return_invoice(sale)))  # as the till sends it
			ret["payments"] = [{"mode_of_payment": self.mop, "amount": -40.92}]
			result = submit_invoice(invoice=ret, data={})
		finally:
			frappe.set_user("Administrator")
		row = frappe.db.get_value("Sales Invoice", result["name"], ["write_off_amount", "loyalty_points", "outstanding_amount"], as_dict=True)
		self.assertEqual((row.write_off_amount, row.loyalty_points, row.outstanding_amount), (-3.98, -398, 0))


class TestReturnAfterPointsExpired(TestDeskReturnOfPointsPaidSale):
	"""P1-1: points restored by a return come back even if the points they used have expired."""

	def setUp(self):
		super().setUp()
		frappe.db.set_value("Loyalty Program", self.program, "from_date", add_days(nowdate(), -60))
		# Spent first (earliest expiry); expired by the time of the return.
		frappe.get_doc({
			"doctype": "Loyalty Point Entry", "company": self.company, "loyalty_program": self.program,
			"loyalty_program_tier": "Base", "customer": self.customer, "invoice_type": "Sales Invoice",
			"loyalty_points": 1000, "purchase_amount": 0, "posting_date": add_days(nowdate(), -50),
			"expiry_date": add_days(nowdate(), -10),
		}).insert(ignore_permissions=True)

	def balance(self):
		from erpnext.accounts.doctype.loyalty_program.loyalty_program import get_loyalty_details

		return get_loyalty_details(self.customer, self.program, expiry_date=nowdate(), company=self.company).loyalty_points

	def till_return(self, sale):
		from pos_next.api.invoices import prepare_return_invoice, submit_invoice

		frappe.set_user(self.cashier)
		try:
			ret = json.loads(frappe.as_json(prepare_return_invoice(sale)))
			ret["payments"] = [{"mode_of_payment": self.mop, "amount": -40.92}]
			return submit_invoice(invoice=ret, data={})["name"]
		finally:
			frappe.set_user("Administrator")

	def test_expired_points_come_back_with_a_fresh_expiry(self):
		from pos_next.api.invoices import submit_invoice

		frappe.set_user(self.cashier)
		try:  # 398 points spent on D-40 from the entry expiring D-10
			sale = submit_invoice(invoice={
				"doctype": "Sales Invoice", "is_pos": 1, "pos_profile": self.profile, "company": self.company,
				"customer": self.customer, "posting_date": add_days(nowdate(), -40), "set_posting_time": 1,
				"items": [{"item_code": self.item, "qty": 1, "uom": "Nos", "price_list_rate": 44.90, "rate": 44.90}],
				"redeem_loyalty_points": 1, "loyalty_points": 398,
				"payments": [{"mode_of_payment": self.mop, "amount": 40.92}],
			}, data={})["name"]
		finally:
			frappe.set_user("Administrator")
		self.assertEqual(str(frappe.db.get_value("Sales Invoice", sale, "posting_date")), add_days(nowdate(), -40))
		self.assertEqual(self.balance(), 10000)  # the sale's own earning has expired too

		ret = self.till_return(sale)
		self.assertEqual(self.balance(), 10398)
		reissued = frappe.get_all("Loyalty Point Entry", filters={"invoice": ret}, fields=["loyalty_points", "expiry_date"])
		self.assertEqual([(r.loyalty_points, str(r.expiry_date)) for r in reissued], [(398, add_days(nowdate(), 30))])

		frappe.get_doc("Sales Invoice", ret).cancel()
		self.assertEqual(self.balance(), 10000)
		self.assertFalse(frappe.db.exists("Loyalty Point Entry", {"invoice": ret}))

	def test_unexpired_points_are_restored_once(self):
		self.till_return(self.points_paid_sale())
		self.assertEqual(self.balance(), 10000)  # all 398 back, the sale's earning gone


class TestPointsTakenBackByAReturn(LoyaltyRedemptionTestCase):
	"""P1-2: points a return takes back after they were spent stay owed past the sale's expiry."""

	def setUp(self):
		super().setUp()
		frappe.db.set_value("Loyalty Program", self.program, "from_date", add_days(nowdate(), -60))
		self.customer = frappe.get_doc({  # no points of its own
			"doctype": "Customer", "customer_name": "_Test P1-2 Customer", "customer_type": "Individual",
			"customer_group": frappe.db.get_value("Customer Group", {"is_group": 0}, "name"),
			"territory": frappe.db.get_value("Territory", {"is_group": 0}, "name"),
			"loyalty_program": self.program,
		}).insert(ignore_permissions=True).name

	def sale(self, rate, days_ago=0, points=0):
		return self.invoice(
			items=[{"item_code": self.item, "qty": 1, "uom": "Nos", "rate": rate, "cost_center": self.cost_center}],
			posting_date=add_days(nowdate(), -days_ago), set_posting_time=1,
			redeem_loyalty_points=1 if points else 0, loyalty_points=points,
		)

	def balance(self, days_ahead=0):
		from erpnext.accounts.doctype.loyalty_program.loyalty_program import get_loyalty_details

		on = add_days(nowdate(), days_ahead)
		return (get_loyalty_details(self.customer, self.program, expiry_date=on, company=self.company) or {}).get("loyalty_points") or 0

	def earn_spend_and_return(self):
		"""S earns 20 (expires in 20 days), T spends them, S is returned today."""
		from erpnext.accounts.doctype.sales_invoice.sales_invoice import make_sales_return

		s = self.sale(20, days_ago=10)
		t = self.sale(1, days_ago=8, points=20)  # 0.20 in points; the 0.80 earns nothing
		ret = make_sales_return(s.name)
		ret.posting_date, ret.set_posting_time = nowdate(), 1
		ret.insert()
		ret.submit()
		return t

	def test_the_debt_outlasts_the_returned_sale_and_later_earning_pays_it(self):
		self.earn_spend_and_return()
		self.assertEqual(self.balance(), -20)
		self.sale(30)  # earns 30, expiring in 30 days
		self.assertEqual(self.balance(), 10)
		self.assertEqual(self.balance(days_ahead=21), 10)  # the returned sale's points expired on day 20
		self.assertEqual(self.balance(days_ahead=31), 0)  # the 30 and the 20 they paid expire together

	def test_points_the_customer_still_has_carry_what_they_can(self):
		frappe.get_doc({
			"doctype": "Loyalty Point Entry", "company": self.company, "loyalty_program": self.program,
			"loyalty_program_tier": "Base", "customer": self.customer, "invoice_type": "Sales Invoice",
			"loyalty_points": 15, "purchase_amount": 0, "posting_date": add_days(nowdate(), -10),
			"expiry_date": add_days(nowdate(), 25),
		}).insert(ignore_permissions=True)
		t = self.earn_spend_and_return()
		self.assertEqual(self.balance(), -5)
		self.assertEqual(self.balance(days_ahead=21), -5)
		self.assertEqual(self.balance(days_ahead=26), -5)  # the 15 expired with the 15 they carried
		rows = frappe.get_all("Loyalty Point Entry", filters={"invoice": t.name, "loyalty_points": ["<", 0]},
			fields=["loyalty_points", "expiry_date"], order_by="loyalty_points")
		self.assertEqual([(r.loyalty_points, str(r.expiry_date)) for r in rows],
			[(-15, add_days(nowdate(), 25)), (-5, "9999-12-31")])
