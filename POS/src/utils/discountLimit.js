// Discount limits checked exactly as the server does (api/discount_rules.py): a percent of the
// original price; the lowest allowed price rounds UP (10% off 4.49 allows 4.05). null = any.
import { ceilCurrency, roundCurrency } from "@/utils/currency"

/** Most a discount may take off `subtotal`: `limit`% of `originalTotal` on top of any offer. */
export function maxDiscountAmount({ originalTotal, subtotal, limit, offerPercent = 0 }) {
	const before = Math.max(0, Number(subtotal) || 0)
	if (limit === null || limit === undefined) {
		return before
	}
	const allowed = Math.min(100, Math.max(0, Number(limit) || 0) + Math.max(0, Number(offerPercent) || 0))
	const lowestTotal = ceilCurrency((Number(originalTotal) || 0) * (1 - allowed / 100))
	return Math.max(0, roundCurrency(before - lowestTotal))
}

/** Whether `total` stays within the limit (exactly: not even a penny under the lowest allowed). */
export function isWithinLimit({ originalTotal, total, limit, offerPercent = 0 }) {
	if (limit === null || limit === undefined) {
		return true
	}
	const maxOff = maxDiscountAmount({ originalTotal, subtotal: originalTotal, limit, offerPercent })
	return roundCurrency(Number(total)) >= roundCurrency(Number(originalTotal) - maxOff)
}

/** The discount `total` gives on `originalTotal`, in percent (2 decimals). */
export function discountPercent(originalTotal, total) {
	const original = Number(originalTotal) || 0
	if (original <= 0) {
		return 0
	}
	return Math.round(((original - Number(total)) / original) * 10000) / 100
}
