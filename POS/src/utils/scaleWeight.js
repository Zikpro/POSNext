// Weighing at the till (P0-5/6/7): a weighed UOM's quantity comes only from a fresh, stable,
// non-zero reading of a connected scale; otherwise the cashier weighs or types it (never 1 kg).

/** A reading older than this is not used (the scale is polled about every second). */
export const SCALE_READING_MAX_AGE_MS = 2000

/** True when `uom` is one of the weighed units (case-insensitive). */
export function isWeighedUom(uom, weighedUoms) {
	const name = String(uom || "").trim().toLowerCase()
	if (!name) return false
	return (weighedUoms || []).some((u) => String(u || "").trim().toLowerCase() === name)
}

/** The weight of a trustworthy `reading` (a WeightReading from the scale app), else null. */
export function freshScaleWeight(reading, { connected = true, now = Date.now() } = {}) {
	if (!connected || !reading) return null
	const valid = typeof reading.isValid === "function" ? reading.isValid() : reading.value > 0 && reading.stable
	if (!valid) return null
	const taken = reading.timestamp instanceof Date ? reading.timestamp.getTime() : new Date(reading.timestamp).getTime()
	if (!Number.isFinite(taken) || now - taken > SCALE_READING_MAX_AGE_MS) return null
	const value = Number(reading.value)
	return Number.isFinite(value) && value > 0 ? value : null
}
