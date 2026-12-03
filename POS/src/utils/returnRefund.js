/**
 * How far a return's money refund is from what it must be (P2 #6): negative = too
 * little, positive = too much, 0 = right (within 1p). A refund must equal the money
 * part of the return; less would silently become store credit. No refund is due when
 * the value goes to the customer's credit or the original was a credit sale.
 */
export function refundDifference({ tendered, required, toCustomerCredit = false, creditSale = false }) {
	if (toCustomerCredit || creditSale) return 0
	const difference = Math.round((Number(tendered || 0) - Number(required || 0)) * 100) / 100
	return Math.abs(difference) <= 0.01 ? 0 : difference
}
