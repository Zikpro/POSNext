# Copyright (c) 2026, BrainWise and contributors
# For license information, please see license.txt

"""Which units the till weighs on the scale (UOM "Weighed on Scale"; P0-5/P0-7)."""

from unittest.mock import patch

import frappe
from frappe.tests import IntegrationTestCase

from pos_next.api import weighing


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

	def test_before_the_field_is_migrated_kg_is_weighed(self):
		with patch.object(weighing.frappe.db, "has_column", return_value=False), patch.object(
			weighing.frappe, "get_all", side_effect=fake_get_all(["Should Not Be Read"], ["Kg", "Nos"])
		):
			self.assertEqual(weighing.get_weighed_uoms(), ["Kg"])

	def test_the_till_receives_the_list_with_its_settings(self):
		from pos_next.pos_next.doctype.pos_settings.pos_settings import get_pos_settings

		profile = frappe.db.get_value("POS Profile", {"disabled": 0}, "name")
		if not profile:
			self.skipTest("No POS Profile on this site")
		settings = get_pos_settings(profile, for_till=1)
		self.assertIn("weighed_uoms", settings)
		self.assertEqual(settings["weighed_uoms"], weighing.get_weighed_uoms())
