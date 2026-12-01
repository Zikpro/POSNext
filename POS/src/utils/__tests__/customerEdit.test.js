import { describe, expect, it } from "vitest"

import { changedCustomerFields, splitMobile } from "../customerEdit"

// P0-1: the till sends only what the cashier changed, and never a blank.
const original = {
	customer_name: "Jane Smith",
	mobile_no: "+44-7700900000",
	email_id: "jane@example.com",
	customer_group: "Retail",
	territory: "United Kingdom",
}

describe("changedCustomerFields", () => {
	it("sends only the phone when only the phone changed", () => {
		expect(changedCustomerFields(original, { ...original, mobile_no: "+44-7700900123" })).toEqual({
			mobile_no: "+44-7700900123",
		})
	})

	it("never sends a blank group, territory or email (the old bug)", () => {
		const blanked = { ...original, customer_group: "", territory: "", email_id: "" }
		expect(changedCustomerFields(original, blanked)).toEqual({})
	})

	it("sends nothing when nothing changed, ignoring spaces", () => {
		expect(changedCustomerFields(original, { ...original, customer_name: " Jane Smith " })).toEqual({})
	})

	it("sends a changed group and territory", () => {
		expect(changedCustomerFields(original, { ...original, customer_group: "Wholesale", territory: "Gibraltar" })).toEqual({
			customer_group: "Wholesale",
			territory: "Gibraltar",
		})
	})

	it("treats a customer with no original values (form not loaded) safely", () => {
		expect(changedCustomerFields(null, { customer_name: "New Name", customer_group: "" })).toEqual({
			customer_name: "New Name",
		})
	})
})

describe("splitMobile", () => {
	it("splits a stored mobile into country code and number", () => {
		expect(splitMobile("+971-501234567")).toEqual({ code: "+971", number: "501234567" })
		expect(splitMobile("07700900123")).toEqual({ code: "", number: "07700900123" })
		expect(splitMobile("")).toEqual({ code: "", number: "" })
	})
})
