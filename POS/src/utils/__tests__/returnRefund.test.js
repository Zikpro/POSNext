import { describe, expect, it } from "vitest"

import { refundDifference } from "../returnRefund"

describe("refundDifference (P2 #6)", () => {
	it("is 0 when the refund equals the return, allowing 1p rounding", () => {
		expect(refundDifference({ tendered: 5, required: 5 })).toBe(0)
		expect(refundDifference({ tendered: 4.99, required: 5 })).toBe(0)
	})

	it("reports a refund that is too little or too much", () => {
		expect(refundDifference({ tendered: 2, required: 5 })).toBe(-3)
		expect(refundDifference({ tendered: 0, required: 5 })).toBe(-5)
		expect(refundDifference({ tendered: 7, required: 5 })).toBe(2)
	})

	it("needs no refund when the value goes to credit or the sale was on credit", () => {
		expect(refundDifference({ tendered: 0, required: 5, toCustomerCredit: true })).toBe(0)
		expect(refundDifference({ tendered: 0, required: 5, creditSale: true })).toBe(0)
	})
})
