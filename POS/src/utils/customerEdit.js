/**
 * Editing a customer at the till (P0-1): only what the cashier changed is sent.
 *
 * The edit form used to send every field, blank where the till did not know the value
 * (customer group, territory), which wiped them. Now the form is filled from the
 * customer's real record and only fields whose value changed, and are not blank, are
 * sent to pos_next.api.customers.update_customer, which also never blanks a field.
 */

export const EDITABLE_CUSTOMER_FIELDS = Object.freeze([
	"customer_name",
	"mobile_no",
	"email_id",
	"customer_group",
	"territory",
])

const clean = (value) => (value === null || value === undefined ? "" : String(value).trim())

/**
 * The fields to send: changed from `original` and not blank.
 * @param {object} original - the customer's values when the form was opened
 * @param {object} current - the values in the form now
 * @returns {object} e.g. { mobile_no: "+44-7700900123" }
 */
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
