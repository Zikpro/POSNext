# Copyright (c) 2025, BrainWise and contributors
# For license information, please see license.txt

import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch

import frappe
from frappe.tests import IntegrationTestCase

from pos_next.api import credit_sales


def _builder_with_result(result):
	builder = Mock()
	builder.select.return_value = builder
	builder.where.return_value = builder
	builder.for_update.return_value = builder
	builder.run.return_value = result
	return builder


def _raise_runtime_error(message):
	raise RuntimeError(str(message))


class TestCreditSales(unittest.TestCase):
	@patch("pos_next.api.credit_sales.frappe.throw", side_effect=_raise_runtime_error)
	@patch("pos_next.api.credit_sales.frappe.qb.from_")
	def test_validate_invoice_credit_rejects_mismatched_customer(self, mock_from, _mock_throw):
		mock_from.return_value = _builder_with_result(
			[
				SimpleNamespace(
					name="SRC-INV",
					outstanding_amount=-100,
					customer="Other Customer",
					company="Sonex",
				)
			]
		)

		with self.assertRaisesRegex(RuntimeError, "does not belong to customer Guest"):
			credit_sales._validate_and_lock_invoice_credit("SRC-INV", 50, "Guest", "Sonex")

	@patch("pos_next.api.credit_sales.frappe.throw", side_effect=_raise_runtime_error)
	@patch("pos_next.api.credit_sales.frappe.qb.from_")
	def test_validate_advance_credit_rejects_mismatched_company(self, mock_from, _mock_throw):
		mock_from.return_value = _builder_with_result(
			[
				SimpleNamespace(
					name="PE-0001",
					unallocated_amount=100,
					party="Guest",
					company="Other Company",
					party_type="Customer",
					payment_type="Receive",
				)
			]
		)

		with self.assertRaisesRegex(RuntimeError, "does not belong to company Sonex"):
			credit_sales._validate_and_lock_advance_credit("PE-0001", 50, "Guest", "Sonex")

	@patch("pos_next.api.credit_sales._create_credit_allocation_journal_entry")
	@patch("pos_next.api.credit_sales._validate_and_lock_invoice_credit")
	@patch("pos_next.api.credit_sales.frappe.get_doc")
	def test_redeem_customer_credit_passes_invoice_context_to_validators(
		self,
		mock_get_doc,
		mock_validate_invoice,
		mock_create_je,
	):
		invoice_doc = Mock()
		invoice_doc.docstatus = 1
		invoice_doc.customer = "Guest"
		invoice_doc.company = "Sonex"
		mock_get_doc.return_value = invoice_doc
		mock_create_je.return_value = "ACC-JV-0001"

		result = credit_sales.redeem_customer_credit(
			"ACC-SINV-0001",
			[
				{
					"type": "Invoice",
					"credit_origin": "SRC-INV",
					"credit_to_redeem": 75,
				}
			],
		)

		self.assertEqual(result, ["ACC-JV-0001"])
		mock_validate_invoice.assert_called_once_with("SRC-INV", 75, "Guest", "Sonex")

	@patch("pos_next.api.credit_sales.frappe.throw", side_effect=_raise_runtime_error)
	def test_create_payment_entry_from_advance_rejects_non_customer_receive_entries(self, _mock_throw):
		invoice_doc = Mock()
		invoice_doc.customer = "Guest"
		invoice_doc.company = "Sonex"

		payment_entry = Mock()
		payment_entry.party_type = "Supplier"
		payment_entry.payment_type = "Pay"

		with patch("pos_next.api.credit_sales.frappe.get_doc", return_value=payment_entry):
			with self.assertRaisesRegex(RuntimeError, "is not a valid customer advance"):
				credit_sales._create_payment_entry_from_advance(invoice_doc, "PE-0001", 25)


class TestCreditJournalCancel(unittest.TestCase):
	def test_a_journal_entry_that_cannot_be_cancelled_stops_the_cancel(self):
		# Swallowed, the sale was cancelled while its credit stayed spent (P2 #4c).
		je = SimpleNamespace(
			accounts=[SimpleNamespace(reference_type="Sales Invoice", reference_name="SINV-1")],
			flags=SimpleNamespace(),
			cancel=Mock(side_effect=frappe.ValidationError("period closed")),
		)
		with patch("pos_next.api.credit_sales.frappe.get_all", return_value=["JE-1"]), \
			patch("pos_next.api.credit_sales.frappe.get_doc", return_value=je), \
			self.assertRaises(frappe.ValidationError):
			credit_sales.cancel_credit_journal_entries("SINV-1")


class TestCreditMethodsAreNotOpenToHTTP(IntegrationTestCase):
	"""P0-3: the credit journal methods are internal; no logged-in user may call them over HTTP."""

	METHODS = (
		"pos_next.api.credit_sales.cancel_credit_journal_entries",
		"pos_next.api.credit_sales.redeem_customer_credit",
	)

	def setUp(self):
		super().setUp()
		frappe.set_user("Administrator")
		frappe.db.savepoint("credit_http_test")
		from pos_next.api.test_role_rules import make_user

		self.cashier = make_user("pos-p03-cashier@example.com", "POSNext Cashier")

	def tearDown(self):
		frappe.set_user("Administrator")
		frappe.db.rollback(save_point="credit_http_test")
		super().tearDown()

	def test_a_cashier_cannot_call_them_over_http(self):
		from frappe.handler import execute_cmd

		frappe.set_user(self.cashier)
		for method in self.METHODS:
			with self.subTest(method=method), self.assertRaises(frappe.PermissionError):
				# the same gate an HTTP call to /api/method/<method> goes through
				execute_cmd(method)

	def test_even_a_system_manager_cannot_call_them_over_http(self):
		from frappe.handler import execute_cmd

		for method in self.METHODS:
			with self.subTest(method=method), self.assertRaises(frappe.PermissionError):
				execute_cmd(method)

	def test_the_cancel_hook_still_calls_it_directly(self):
		# Server code calls the function directly, not over HTTP: still works.
		with patch("pos_next.api.credit_sales.frappe.get_all", return_value=[]) as get_all:
			credit_sales.cancel_credit_journal_entries("ACC-SINV-NOT-A-REAL-ONE")
		get_all.assert_called()
