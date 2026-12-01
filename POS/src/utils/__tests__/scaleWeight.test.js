import { describe, expect, it } from "vitest"

import { SCALE_READING_MAX_AGE_MS, freshScaleWeight, isWeighedUom } from "../scaleWeight"

// P0-5 / P0-6 / P0-7: a weighed item's quantity comes only from a fresh, stable reading.
const NOW = 1_700_000_000_000
const reading = (values = {}) => ({
	value: 0.5,
	stable: true,
	timestamp: new Date(NOW - 300),
	isValid() {
		return this.value > 0 && this.stable
	},
	...values,
})

describe("isWeighedUom", () => {
	it("matches the weighed units, ignoring case and spaces", () => {
		expect(isWeighedUom("Kg", ["Kg"])).toBe(true)
		expect(isWeighedUom(" kg ", ["Kg"])).toBe(true)
		expect(isWeighedUom("Gram", ["Kg", "Gram"])).toBe(true)
	})

	it("does not treat other units as weighed", () => {
		expect(isWeighedUom("Nos", ["Kg"])).toBe(false)
		expect(isWeighedUom("", ["Kg"])).toBe(false)
		expect(isWeighedUom("Kg", [])).toBe(false)
	})
})

describe("freshScaleWeight", () => {
	it("returns the weight of a fresh, stable reading from a connected scale", () => {
		expect(freshScaleWeight(reading(), { connected: true, now: NOW })).toBe(0.5)
	})

	it("refuses a stale reading (the scale stopped answering)", () => {
		const old = reading({ timestamp: new Date(NOW - SCALE_READING_MAX_AGE_MS - 1) })
		expect(freshScaleWeight(old, { connected: true, now: NOW })).toBeNull()
	})

	it("refuses an unstable or zero reading", () => {
		expect(freshScaleWeight(reading({ stable: false }), { connected: true, now: NOW })).toBeNull()
		expect(freshScaleWeight(reading({ value: 0 }), { connected: true, now: NOW })).toBeNull()
	})

	it("refuses any reading when the scale is not connected, and no reading at all", () => {
		expect(freshScaleWeight(reading(), { connected: false, now: NOW })).toBeNull()
		expect(freshScaleWeight(null, { connected: true, now: NOW })).toBeNull()
	})

	it("accepts a plain object reading with an ISO timestamp", () => {
		const plain = { value: 1.25, stable: true, timestamp: new Date(NOW - 100).toISOString() }
		expect(freshScaleWeight(plain, { connected: true, now: NOW })).toBe(1.25)
	})
})
