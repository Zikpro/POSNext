// Editing a customer at the till (P0-1): only changed, non-blank fields are sent (nothing wiped).

export const EDITABLE_CUSTOMER_FIELDS = Object.freeze([
	"customer_name",
	"mobile_no",
	"email_id",
	"customer_group",
	"territory",
])

const clean = (value) => (value === null || value === undefined ? "" : String(value).trim())

/** Fields changed from `original` and not blank, e.g. { mobile_no: "+44-7700900123" }. */
export function changedCustomerFields(original, current) {
	const changes = {}
	for (const field of EDITABLE_CUSTOMER_FIELDS) {
		const now = clean(current?.[field])
		if (now && now !== clean(original?.[field])) {
			changes[field] = now
		}
	}
	return changes
}

/** Split a stored mobile ("+44-7700900123") into its country code and number. */
export function splitMobile(mobile) {
	const value = clean(mobile)
	if (!value) return { code: "", number: "" }
	if (value.includes("-")) {
		const [code, ...rest] = value.split("-")
		return { code, number: rest.join("-") }
	}
	return { code: "", number: value }
}
