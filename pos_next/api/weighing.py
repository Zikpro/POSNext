# Copyright (c) 2026, BrainWise and contributors
# For license information, please see license.txt

"""Which units are weighed on the scale (P0-5, P0-7).

A UOM ticked "Weighed on Scale" (Custom Field UOM.pos_next_weighed_on_scale) is sold by
weight: the till takes the quantity of items sold in that unit from the weighing scale,
and the scale fills only their quantity input. The till receives the list with its
settings as "weighed_uoms".

Until any UOM is ticked (or before the field is migrated), the units named "Kg" are
weighed, which is what the till did before this setting existed.
"""

import frappe

FIELD = "pos_next_weighed_on_scale"


def get_weighed_uoms():
	"""Names of the units sold by weight (see the module notes)."""
	if frappe.db.has_column("UOM", FIELD):
		ticked = frappe.get_all("UOM", filters={FIELD: 1}, pluck="name")
		if ticked:
			return sorted(ticked)
	return sorted(name for name in frappe.get_all("UOM", pluck="name") if name.strip().lower() == "kg")


def add_weighed_uoms(settings):
	"""Add "weighed_uoms" to the till settings dict, in place, and return it."""
	if settings is not None:
		settings["weighed_uoms"] = get_weighed_uoms()
	return settings
