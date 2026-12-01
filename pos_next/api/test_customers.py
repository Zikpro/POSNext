# Copyright (c) 2025, BrainWise and contributors
# For license information, please see license.txt

import unittest
from unittest.mock import Mock, patch

from pos_next.api.customers import (
    _get_customer_assignment_context,
    create_customer,
    get_customers,
    get_default_loyalty_program_from_settings,
)


class TestCustomersAPI(unittest.TestCase):
    @patch("pos_next.api.customers.frappe.logger")
    @patch("pos_next.api.customers.frappe.get_all")
    @patch("pos_next.api.customers.frappe.db")
    def test_get_customers_applies_search_term_filters(self, mock_db, mock_get_all, mock_logger):
        mock_logger.return_value = Mock()
        mock_get_all.return_value = []

        get_customers(search_term="john", limit=10)

        mock_get_all.assert_called_once()
        kwargs = mock_get_all.call_args.kwargs
        self.assertEqual(kwargs["filters"], {"disabled": 0})
        self.assertEqual(
            kwargs["or_filters"],
            [
                ["Customer", "name", "like", "%john%"],
                ["Customer", "customer_name", "like", "%john%"],
                ["Customer", "mobile_no", "like", "%john%"],
                ["Customer", "email_id", "like", "%john%"],
            ],
        )

    @patch("pos_next.api.customers.frappe.db")
    def test_get_default_loyalty_program_from_settings_uses_explicit_pos_profile(self, mock_db):
        mock_db.get_value.return_value = "LOYALTY-A"

        result = get_default_loyalty_program_from_settings(pos_profile="POS-A")

        self.assertEqual(result, "LOYALTY-A")
        mock_db.get_value.assert_called_once_with(
            "POS Settings",
            {"enabled": 1, "pos_profile": "POS-A"},
            "default_loyalty_program",
        )

    @patch("pos_next.api.customers.frappe.get_cached_value")
    @patch("pos_next.api.customers.frappe.get_all")
    def test_get_default_loyalty_program_from_settings_skips_ambiguous_company_context(
        self,
        mock_get_all,
        mock_get_cached_value,
    ):
        mock_get_all.return_value = [
            Mock(pos_profile="POS-1", default_loyalty_program="LOYALTY-A"),
            Mock(pos_profile="POS-2", default_loyalty_program="LOYALTY-B"),
        ]
        mock_get_cached_value.side_effect = ["Company A", "Company A"]

        result = get_default_loyalty_program_from_settings(company="Company A")

        self.assertIsNone(result)

    @patch("pos_next.api.customers.frappe.local", new=Mock(form_dict={"company": "Company A", "pos_profile": "POS-A"}))
    @patch("pos_next.api.customers.frappe.flags", new=Mock(pos_next_customer_company=None, pos_next_customer_pos_profile=None))
    def test_get_customer_assignment_context_uses_request_context(self):
        company, pos_profile = _get_customer_assignment_context()

        self.assertEqual(company, "Company A")
        self.assertEqual(pos_profile, "POS-A")

    @patch("pos_next.api.customers.frappe.flags", new=Mock(pos_next_customer_company=None, pos_next_customer_pos_profile=None))
    @patch("pos_next.api.customers.frappe.get_doc")
    @patch("pos_next.api.customers.get_default_loyalty_program_from_settings")
    @patch("pos_next.api.customers.frappe.has_permission")
    def test_create_customer_uses_pos_profile_for_loyalty_assignment(
        self,
        mock_has_permission,
        mock_get_loyalty,
        mock_get_doc,
    ):
        mock_has_permission.return_value = True
        mock_get_loyalty.return_value = "LOYALTY-A"

        customer_doc = Mock()
        customer_doc.as_dict.return_value = {"name": "CUST-0001", "loyalty_program": "LOYALTY-A"}
        mock_get_doc.return_value = customer_doc

        result = create_customer(
            customer_name="John Doe",
            customer_group="Individual",
            territory="All Territories",
            pos_profile="POS-A",
        )

        mock_get_loyalty.assert_called_once_with(company=None, pos_profile="POS-A")
        customer_doc.insert.assert_called_once_with()
        self.assertEqual(result["loyalty_program"], "LOYALTY-A")


import frappe
from frappe.tests import IntegrationTestCase


class TestUpdateCustomerKeepsData(IntegrationTestCase):
    """P0-1: editing a customer at the till changes only what was changed.

    Real customers and contacts, edited as a user with only POSNext Cashier (and Sales
    User where a contact is changed). Rolled back to a savepoint after every test.
    """

    def setUp(self):
        super().setUp()
        frappe.set_user("Administrator")
        frappe.db.savepoint("update_customer_test")
        from pos_next.api.test_role_rules import make_user

        groups = frappe.get_all("Customer Group", filters={"is_group": 0}, pluck="name", limit=2)
        territories = frappe.get_all("Territory", pluck="name", limit=2)
        if len(groups) < 2 or len(territories) < 2:
            self.skipTest("Needs two customer groups and two territories")
        self.group, self.other_group = groups
        self.territory, self.other_territory = territories
        self.cashier = make_user("pos-p01-cashier@example.com", "POSNext Cashier")
        self.sales_cashier = make_user("pos-p01-sales@example.com", "POSNext Cashier", "Sales User")

    def tearDown(self):
        frappe.set_user("Administrator")
        frappe.db.rollback(save_point="update_customer_test")
        super().tearDown()

    def make_customer(self, **values):
        doc = frappe.get_doc({
            "doctype": "Customer", "customer_name": "_Test P0-1 Customer", "customer_type": "Individual",
            "customer_group": self.group, "territory": self.territory, **values,
        }).insert(ignore_permissions=True)
        return doc.name

    def update_as(self, user, customer, **values):
        from pos_next.api.customers import update_customer

        frappe.set_user(user)
        try:
            return update_customer(customer, **values)
        finally:
            frappe.set_user("Administrator")

    def stored(self, customer):
        return frappe.db.get_value(
            "Customer", customer, ["customer_name", "customer_group", "territory", "mobile_no", "email_id"], as_dict=True
        )

    def test_a_phone_change_keeps_group_and_territory(self):
        customer = self.make_customer()
        self.update_as(self.cashier, customer, mobile_no="+44-7700900123")
        row = self.stored(customer)
        self.assertEqual((row.customer_group, row.territory), (self.group, self.territory))
        self.assertEqual(row.mobile_no, "+44-7700900123")

    def test_blank_group_territory_name_email_are_ignored(self):
        # What the old till sent for every edit: blank group and territory.
        customer = self.make_customer(email_id="keep@example.com")
        self.update_as(self.sales_cashier, customer, customer_name="", customer_group="", territory="", email_id="", mobile_no="")
        row = self.stored(customer)
        self.assertEqual(
            (row.customer_name, row.customer_group, row.territory, row.email_id),
            ("_Test P0-1 Customer", self.group, self.territory, "keep@example.com"),
        )

    def test_group_territory_and_name_can_be_changed(self):
        customer = self.make_customer()
        result = self.update_as(
            self.cashier, customer, customer_name="Renamed", customer_group=self.other_group, territory=self.other_territory
        )
        row = self.stored(customer)
        self.assertEqual((row.customer_name, row.customer_group, row.territory), ("Renamed", self.other_group, self.other_territory))
        self.assertEqual(result.customer_group, self.other_group)

    def test_an_unknown_group_or_territory_is_refused(self):
        customer = self.make_customer()
        with self.assertRaisesRegex(frappe.ValidationError, "does not exist"):
            self.update_as(self.cashier, customer, customer_group="No Such Group")
        with self.assertRaisesRegex(frappe.ValidationError, "does not exist"):
            self.update_as(self.cashier, customer, territory="No Such Territory")

    def test_email_goes_to_the_primary_contact_and_sticks(self):
        customer = self.make_customer(email_id="old@example.com", mobile_no="+44-7700900000")
        contact = frappe.db.get_value("Customer", customer, "customer_primary_contact")
        self.assertTrue(contact)  # ERPNext made one from the email/mobile
        self.update_as(self.sales_cashier, customer, email_id="new@example.com")
        self.assertEqual(self.stored(customer).email_id, "new@example.com")
        self.assertEqual(frappe.db.get_value("Contact", contact, "email_id"), "new@example.com")
        self.assertEqual(self.stored(customer).mobile_no, "+44-7700900000")  # untouched

    def test_without_contact_permission_a_contact_change_is_refused_clearly(self):
        customer = self.make_customer(email_id="old@example.com")
        with self.assertRaisesRegex(frappe.PermissionError, "change this customer's mobile or email"):
            self.update_as(self.cashier, customer, email_id="new@example.com")
        self.assertEqual(self.stored(customer).email_id, "old@example.com")

    def test_a_user_who_cannot_edit_customers_is_refused(self):
        from pos_next.api.test_role_rules import make_role, make_user

        viewer = make_user("pos-p01-viewer@example.com", make_role("_Test P0-1 No Customer Write"))
        customer = self.make_customer()
        with self.assertRaises(frappe.PermissionError):
            self.update_as(viewer, customer, customer_group=self.other_group)
        self.assertEqual(self.stored(customer).customer_group, self.group)
