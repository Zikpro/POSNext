/**
 * Weighing at the till (P0-5, P0-6, P0-7).
 *
 * A unit is weighed when its UOM is ticked "Weighed on Scale" (the server sends the
 * list as settings.weighed_uoms; until any is ticked, "Kg" is weighed). An item sold in
 * a weighed unit takes its quantity from the scale, but only from a reading that is
 * fresh, stable, above zero and from a connected scale. Anything else means "no weight":
 * the item is not added at a guessed 1 kg, the cashier is asked to weigh it or type it.
 */

/** A reading older than this is not used (the scale is polled about every second). */
export const SCALE_READING_MAX_AGE_MS = 2000

/** True when `uom` is one of the weighed units (case-insensitive). */
export function isWeighedUom(uom, weighedUoms) {
	const name = String(uom || "").trim().toLowerCase()
	if (!name) return false
	return (weighedUoms || []).some((u) => String(u || "").trim().toLowerCase() === name)
}

/**
 * The weight to use, or null when there is no trustworthy reading.
 * @param {object|null} reading - a WeightReading from the scale app (value, stable,
 *   timestamp, isValid())
 * @param {object} [opts]
 * @param {boolean} [opts.connected] - whether the scale is connected
 * @param {number} [opts.now] - current time in ms (for tests)
 * @returns {number|null}
 */
export function freshScaleWeight(reading, { connected = true, now = Date.now() } = {}) {
	if (!connected || !reading) return null
	const valid = typeof reading.isValid === "function" ? reading.isValid() : reading.value > 0 && reading.stable
	if (!valid) return null
	const taken = reading.timestamp instanceof Date ? reading.timestamp.getTime() : new Date(reading.timestamp).getTime()
	if (!Number.isFinite(taken) || now - taken > SCALE_READING_MAX_AGE_MS) return null
	const value = Number(reading.value)
	return Number.isFinite(value) && value > 0 ? value : null
}
