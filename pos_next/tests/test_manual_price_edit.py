# Copyright (c) 2026, BrainWise and contributors
# For license information, please see license.txt

"""validate_manual_rate_edit: permission, limit and POS Settings fallback."""

import frappe

from pos_next.api.invoices import validate_manual_rate_edit
from pos_next.tests.test_role_rules import (
	ROLE_CASHIER,
	ROLE_MANAGER,
	TILL_A,
	RoleRulesTestCase,
	make_pos_settings,
	make_rule,
	make_user,
)

UNKNOWN_TILL = "_Test POS Rule Till Without Settings"


def edit(rate, original_rate=100, **values):
	item = {"is_rate_manually_edited": 1, "item_code": "ITEM-1", "rate": rate, "original_rate": original_rate}
	item.update(values)
	return item


def rules(**values):
	base = {
		"allow_any_discount": 0,
		"max_discount_percent": 10,
		"allow_item_discount": 1,
		"allow_additional_discount": 1,
		"allow_rate_edit": 1,
		"allow_return_without_receipt": 0,
		"allow_award_loyalty_points": 0,
		"source": "rules",
	}
	base.update(values)
	return base


class TestValidateManualRateEditWithRules(RoleRulesTestCase):
	"""The rules passed in (as update_invoice does)."""

	def check(self, item, **rule_values):
		return validate_manual_rate_edit(item, TILL_A, rules(**rule_values))


	def test_rate_must_be_above_zero(self):
		result = self.check(edit(0))
		self.assertFalse(result["valid"])
		self.assertIn("must be greater than zero", result["message"])


	def test_permission_denied(self):
		result = self.check(edit(95), allow_rate_edit=0)
		self.assertFalse(result["valid"])
		self.assertIn("not allowed to change the price of ITEM-1", result["message"])

	def test_permission_allowed_price_increase_ignores_the_limit(self):
		self.assertTrue(self.check(edit(120), max_discount_percent=0)["valid"])

	def test_reduction_at_the_limit_is_valid(self):
		self.assertTrue(self.check(edit(90))["valid"])

	def test_reduction_just_above_the_limit_is_refused(self):
		result = self.check(edit(89.99))
		self.assertFalse(result["valid"])
		self.assertEqual(result["message"], "Discount 10.01% on ITEM-1 (price change) is above your limit of 10%.")


	def test_rounding_never_lets_a_price_change_go_over_the_limit(self):
		# 10% off 0.99 is 0.891: 0.90 is the lowest price allowed (rounded UP).
		self.assertTrue(self.check(edit(0.90, original_rate=0.99))["valid"])
		self.assertFalse(self.check(edit(0.89, original_rate=0.99))["valid"])
		# 10% off 4.49 is 4.041: 4.05 allowed, 4.04 (10.02%) refused.
		self.assertTrue(self.check(edit(4.05, original_rate=4.49))["valid"])
		self.assertFalse(self.check(edit(4.04, original_rate=4.49))["valid"])


class TestValidateManualRateEditForTheUser(RoleRulesTestCase):
	"""No rules passed in: the session user's own rules are worked out."""

	def check_as(self, user, item, pos_profile=TILL_A):
		frappe.set_user(user)
		try:
			return validate_manual_rate_edit(item, pos_profile)
		finally:
			frappe.set_user("Administrator")

	def test_the_users_rule_is_used(self):
		cashier = make_user("pos-rule-cashier@example.com", ROLE_CASHIER)
		make_rule(ROLE_CASHIER, allow_rate_edit=1, max_discount_percent=5)
		self.assertTrue(self.check_as(cashier, edit(95))["valid"])
		self.assertFalse(self.check_as(cashier, edit(94))["valid"])

	def test_the_users_rule_can_deny_the_change(self):
		cashier = make_user("pos-rule-cashier@example.com", ROLE_CASHIER)
		make_rule(ROLE_CASHIER, allow_rate_edit=0, max_discount_percent=50)
		self.assertFalse(self.check_as(cashier, edit(99))["valid"])

	def test_the_most_generous_role_wins(self):
		user = make_user("pos-rule-two@example.com", ROLE_CASHIER, ROLE_MANAGER)
		make_rule(ROLE_CASHIER, allow_rate_edit=0, max_discount_percent=5)
		make_rule(ROLE_MANAGER, allow_rate_edit=1, allow_any_discount=1)
		self.assertTrue(self.check_as(user, edit(40))["valid"])

	def test_system_manager_may_change_any_price_once_the_site_has_rules(self):
		admin = make_user("pos-rule-admin@example.com", "System Manager")
		make_rule(ROLE_CASHIER, allow_rate_edit=0)
		self.assertTrue(self.check_as(admin, edit(20))["valid"])

	# Fallback: no POS Role Rule applies, so POS Settings decides, as before.


	def test_fallback_pos_settings_limit(self):
		cashier = make_user("pos-rule-cashier@example.com", ROLE_CASHIER)
		make_pos_settings(TILL_A, allow_user_to_edit_rate=1, max_discount_allowed=10)
		self.assertTrue(self.check_as(cashier, edit(90))["valid"])
		result = self.check_as(cashier, edit(85))
		self.assertFalse(result["valid"])
		self.assertIn("above your limit of 10%", result["message"])

	def test_fallback_pos_settings_rate_editing_off(self):
		cashier = make_user("pos-rule-cashier@example.com", ROLE_CASHIER)
		make_pos_settings(TILL_A, allow_user_to_edit_rate=0)
		self.assertFalse(self.check_as(cashier, edit(99))["valid"])

	def test_fallback_without_pos_settings_refuses(self):
		# No POS Settings for this till: the defaults keep price editing off.
		cashier = make_user("pos-rule-cashier@example.com", ROLE_CASHIER)
		self.assertFalse(self.check_as(cashier, edit(99), pos_profile=UNKNOWN_TILL)["valid"])

	def test_a_rule_for_another_role_does_not_replace_the_fallback(self):
		cashier = make_user("pos-rule-cashier@example.com", ROLE_CASHIER)
		make_rule(ROLE_MANAGER, allow_rate_edit=1, allow_any_discount=1)
		make_pos_settings(TILL_A, allow_user_to_edit_rate=1, max_discount_allowed=10)
		self.assertFalse(self.check_as(cashier, edit(85))["valid"])


class TestAlignDiscountWithRate(RoleRulesTestCase):
	"""_align_discount_with_rate: the discount fields describe the price actually charged,
	so ERPNext (16.60+) keeps the percent instead of resetting it to 0."""

	def row(self, price_list_rate, rate, discount_percentage=0, discount_amount=0):
		return frappe.get_doc({
			"doctype": "Sales Invoice Item", "item_code": "ITEM-1", "qty": 1,
			"price_list_rate": price_list_rate, "rate": rate,
			"discount_percentage": discount_percentage, "discount_amount": discount_amount,
		})

	def align(self, item):
		from pos_next.api.invoices import _align_discount_with_rate

		_align_discount_with_rate(item)
		return round(item.discount_percentage, 2), round(item.discount_amount, 2)

	def test_rounded_up_price_gets_its_true_percent(self):
		# 10% off 2.99 is charged 2.70 (rounded up): the line says 9.70%, 0.29 off.
		self.assertEqual(self.align(self.row(2.99, 2.70, 10)), (9.70, 0.29))

	def test_the_percent_gives_back_the_same_price(self):
		item = self.row(2.99, 2.70, 10)
		self.align(item)
		erpnext_price = round(item.price_list_rate - round(item.price_list_rate * item.discount_percentage / 100, 2), 2)
		self.assertEqual(erpnext_price, 2.70)


	def test_a_discount_given_as_an_amount_gets_its_percent_too(self):
		self.assertEqual(self.align(self.row(4.49, 4.05, 0, 0.44)), (9.80, 0.44))

