# Copyright (c) 2026, BrainWise and contributors
# For license information, please see license.txt

"""Which units the till weighs on the scale (UOM "Weighed on Scale"; P0-5/P0-7)."""

import unittest
from types import SimpleNamespace
from unittest.mock import patch

import frappe
from frappe.tests import IntegrationTestCase

from pos_next.api import items, weighing


def fake_get_all(ticked, all_names):
	def get_all(doctype, filters=None, pluck=None, **kwargs):
		return list(ticked) if filters else list(all_names)

	return get_all


class TestWeighedUoms(IntegrationTestCase):
	def test_ticked_units_are_the_weighed_ones(self):
		with patch.object(weighing.frappe.db, "has_column", return_value=True), patch.object(
			weighing.frappe, "get_all", side_effect=fake_get_all(["Kg", "Gram"], ["Kg", "Gram", "Nos"])
		):
			self.assertEqual(weighing.get_weighed_uoms(), ["Gram", "Kg"])

	def test_with_nothing_ticked_kg_is_weighed_as_before(self):
		with patch.object(weighing.frappe.db, "has_column", return_value=True), patch.object(
			weighing.frappe, "get_all", side_effect=fake_get_all([], ["kg", "Nos", "Box"])
		):
			self.assertEqual(weighing.get_weighed_uoms(), ["kg"])


	def test_the_till_receives_the_list_with_its_settings(self):
		from pos_next.pos_next.doctype.pos_settings.pos_settings import get_pos_settings

		profile = frappe.db.get_value("POS Profile", {"disabled": 0}, "name")
		if not profile:
			self.skipTest("No POS Profile on this site")
		settings = get_pos_settings(profile, for_till=1)
		self.assertIn("weighed_uoms", settings)
		self.assertEqual(settings["weighed_uoms"], weighing.get_weighed_uoms())


@patch("pos_next.services.barcode.resolve_barcode", return_value=None)
class TestSearchByBarcode(unittest.TestCase):
	@patch("pos_next.api.items.frappe.log_error")
	@patch("pos_next.api.items.frappe.db.get_value", return_value=None)
	def test_unknown_barcode_raises_not_found_without_error_log(self, _get_value, log_error, _resolve):
		with self.assertRaises(items.BarcodeNotFoundError) as ctx:
			items.search_by_barcode("0000NOPE", "Any Profile")

		self.assertIn("0000NOPE", str(ctx.exception))
		log_error.assert_not_called()


	@patch("pos_next.api.items.frappe.log_error")
	@patch("pos_next.api.items.frappe.get_cached_doc")
	@patch("pos_next.api.items.frappe.db.get_value")
	def test_other_failures_keep_their_reason(self, get_value, get_cached_doc, log_error, _resolve):
		get_value.return_value = frappe._dict(parent="ITEM-NOT-FOR-SALE", uom=None)
		profile = SimpleNamespace(warehouse="Stores", selling_price_list="Standard Selling", company="Co")
		item = SimpleNamespace(is_sales_item=0)
		get_cached_doc.side_effect = lambda doctype, name: profile if doctype == "POS Profile" else item

		with self.assertRaises(frappe.ValidationError) as ctx:
			items.search_by_barcode("123", "Any Profile")

		self.assertNotIsInstance(ctx.exception, items.BarcodeNotFoundError)
		self.assertIn("ITEM-NOT-FOR-SALE", str(ctx.exception))
		log_error.assert_called_once()
