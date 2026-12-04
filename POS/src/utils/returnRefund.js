// Refund entered minus refund due (P2 #6): < 0 too little, > 0 too much, 0 right (within 1p).
// Nothing is due when the value goes to customer credit or the original was a credit sale.
export function refundDifference({ tendered, required, toCustomerCredit = false, creditSale = false }) {
	if (toCustomerCredit || creditSale) return 0
	const difference = Math.round((Number(tendered || 0) - Number(required || 0)) * 100) / 100
	return Math.abs(difference) <= 0.01 ? 0 : difference
}
