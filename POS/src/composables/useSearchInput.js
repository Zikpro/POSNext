import { ref, watch, nextTick, onMounted, onUnmounted } from "vue"
import { QueuedMutex } from "@/utils/mutex"
import { parseError } from "@/utils/errorHandler"
import { playBarcodeErrorBeep, unlockBarcodeBeep } from "@/utils/barcodeBeep"

/** exc_type the barcode API raises when no item matches the barcode. */
const BARCODE_NOT_FOUND = "BarcodeNotFoundError"

/** Device-level: the scanner and Auto-Add switches survive POS reloads (P1-11). */
const SCANNER_SETTINGS_KEY = "pos_scanner_settings"

/** Saved switches; anything missing or unreadable counts as off. */
function loadScannerSettings() {
	try {
		const saved = JSON.parse(localStorage.getItem(SCANNER_SETTINGS_KEY))
		const autoAdd = saved?.autoAdd === true
		return { scanner: saved?.scanner === true || autoAdd, autoAdd }
	} catch {
		return { scanner: false, autoAdd: false }
	}
}

function saveScannerSettings(scanner, autoAdd) {
	try {
		localStorage.setItem(SCANNER_SETTINGS_KEY, JSON.stringify({ scanner, autoAdd }))
	} catch {
		// Private mode or full storage: the switches just reset on the next load
	}
}

/** A scanner types the whole barcode within milliseconds of its F4 prefix (P1-10). */
const SCAN_KEY_GAP_MS = 200

/** Longest gap between characters a scanner leaves; a person typing leaves more (P2 #10). */
const SCANNER_CHAR_GAP_MS = 50

/**
 * Composable for search input, barcode scanning, and auto-add logic.
 *
 * Owns all search-input state, timers, and event handlers with proper
 * concurrency control.  Extracted from ItemsSelector.vue.
 *
 * Concurrency model:
 *   - On Enter (or auto-add timeout), the barcode is **snapshotted** from the
 *     DOM input immediately, then the input is cleared so the next scan starts
 *     into a clean field.
 *   - The snapshot is pushed into a {@link QueuedMutex}-backed queue
 *     (`processBarcodeScan`), which processes barcode lookups sequentially.
 *   - This guarantees no barcode is ever lost, even when scanning different
 *     items faster than the API can respond (~50 ms between scans).
 *
 * A failed scan sets `scanError`, shown under the search bar until the next
 * scan or a dismiss. A newer failure replaces it (a repeat of the same one
 * counts up) and a successful scan clears it, so messages never stack.
 * An unknown barcode also plays a short beep (throttled in barcodeBeep.js).
 *
 * @param {Object} options
 * @param {Object} options.itemStore          - Pinia item-search store
 * @param {(item: Object, autoAdd: boolean) => boolean} options.onItemFound
 *        Component's selectItem(). Returns true if item was accepted.
 * @param {import('vue').Ref<boolean>} options.isAnyDialogOpen
 */
export function useSearchInput({ itemStore, onItemFound, isAnyDialogOpen }) {
	// --- Reactive state (exposed) ---
	const searchInputRef = ref(null)
	const saved = loadScannerSettings()
	const scannerEnabled = ref(saved.scanner)
	const autoAddEnabled = ref(saved.autoAdd)
	/** @type {import('vue').Ref<{id: number, kind: 'not_found'|'failed', barcode: string, reason: string, count: number}|null>} */
	const scanError = ref(null)

	// --- Internal (non-reactive) ---
	let autoSearchTimer = null
	let lastInputAt = 0
	let typedByHand = false
	let scanErrorId = 0
	/** @type {{barcode: string, timer: ReturnType<typeof setTimeout>|null}|null} */
	let heldScan = null
	const barcodeQueue = new QueuedMutex({ timeout: 10000, name: "BarcodeSearch" })

	// ---- Timer helpers ----

	function clearAutoSearchTimer() {
		if (autoSearchTimer) {
			clearTimeout(autoSearchTimer)
			autoSearchTimer = null
		}
	}

	// ---- Focus ----

	function focusSearchInput() {
		nextTick(() => {
			if (searchInputRef.value) {
				searchInputRef.value.focus()
			}
		})
	}

	/** True when the search bar is on screen and no dialog, overlay or lock screen covers it. */
	function isSearchInputReachable(input) {
		if (!input || input.disabled || !input.isConnected) return false
		const rect = input.getBoundingClientRect()
		if (!rect.width || !rect.height) return false
		if (typeof document.elementFromPoint !== "function") return true
		const topElement = document.elementFromPoint(rect.left + rect.width / 2, rect.top + rect.height / 2)
		return input === topElement || input.contains(topElement)
	}

	/**
	 * Scanners set up with an F4 prefix send F4 before the barcode. F4 moves the
	 * cursor to an empty search bar wherever it was, synchronously, because the
	 * barcode keys follow within milliseconds. Alt+F4 and other modified presses
	 * are left alone. While a dialog or overlay is open the scan is held back
	 * (holdScanKey), so it can neither reach the cart behind it nor be typed into
	 * the dialog, e.g. as a quantity (P1-10).
	 */
	function handleGlobalKeyDown(event) {
		if (heldScan) {
			holdScanKey(event)
			return
		}
		if (event.key !== "F4" || event.altKey || event.ctrlKey || event.metaKey || event.shiftKey) {
			return
		}
		// Stop the browser's own F4 action (e.g. opening the address bar list)
		event.preventDefault()

		const input = searchInputRef.value
		if (isAnyDialogOpen?.value || !isSearchInputReachable(input)) {
			heldScan = { barcode: "", timer: null }
			restartHeldScanTimer()
			return
		}

		clearAutoSearchTimer()
		itemStore.clearSearch()
		input.value = ""
		input.focus()
	}

	/**
	 * Swallow the keys of a scan made while a dialog is open: the barcode characters
	 * and its Enter never reach the focused field. Ends on Enter, on any other key, or
	 * after a pause no scanner makes; a held barcode is reported, never added.
	 */
	function holdScanKey(event) {
		const typed = event.key.length === 1 && !event.ctrlKey && !event.metaKey && !event.altKey
		if (!typed && event.key !== "Enter" && event.key !== "Shift") {
			endHeldScan()
			return
		}
		event.preventDefault()
		event.stopImmediatePropagation()
		if (event.key === "Enter") {
			endHeldScan()
		} else if (typed) {
			heldScan.barcode += event.key
			restartHeldScanTimer()
		}
	}

	function restartHeldScanTimer() {
		clearTimeout(heldScan.timer)
		heldScan.timer = setTimeout(endHeldScan, SCAN_KEY_GAP_MS)
	}

	function endHeldScan() {
		if (!heldScan) return
		clearTimeout(heldScan.timer)
		const { barcode } = heldScan
		heldScan = null
		if (barcode) {
			showScanError("failed", barcode, __("It was scanned while a window was open, so it was not added. Close the window and scan it again."))
			playBarcodeErrorBeep()
		}
	}

	// ---- Scan error message ----

	function clearScanError() {
		scanError.value = null
	}

	/** Show a scan error, replacing the current one; the same error again counts up. */
	function showScanError(kind, barcode, reason = "") {
		const current = scanError.value
		const isRepeat = current?.kind === kind && current.barcode === barcode && current.reason === reason
		scanError.value = { id: ++scanErrorId, kind, barcode, reason, count: isRepeat ? current.count + 1 : 1 }
	}

	/** Why a lookup failed, when the barcode was not simply unknown. */
	function getLookupFailureReason(error) {
		if (!error?.exc_type && (error instanceof TypeError || navigator.onLine === false)) {
			return __("The till can't reach the server. Check the connection and scan again.")
		}
		return parseError(error).message
	}

	// ---- Clear ----

	/** Atomic clear: timer -> store -> DOM input.value -> refocus */
	function clearSearchAndResetInput() {
		clearAutoSearchTimer()
		itemStore.clearSearch()
		if (searchInputRef.value) {
			searchInputRef.value.value = ""
		}
		if (scannerEnabled.value || autoAddEnabled.value) {
			focusSearchInput()
		}
	}

	// ---- Event handlers ----

	function handleKeyDown(event) {
		if (event.key === "Enter") {
			event.preventDefault()
			clearAutoSearchTimer()

			// Snapshot the barcode NOW from the DOM input, before anything overwrites it
			const barcode = searchInputRef.value?.value?.trim() || itemStore.searchTerm?.trim()
			if (barcode) {
				// Clear input immediately so next scan starts clean
				itemStore.clearSearch()
				if (searchInputRef.value) searchInputRef.value.value = ""

				// Queue the search with the captured barcode
				processBarcodeScan(barcode, autoAddEnabled.value)
			}
			return
		}
		// All other keys: no special handling needed.
		// Dead scanner-speed-detection code removed.
	}

	/**
	 * Handles the `input` event on the search <input>.
	 *
	 * Two independent timers exist by design:
	 *   1. itemStore.setSearchTerm() triggers the store's own debounce for
	 *      updating the displayed item grid.
	 *   2. autoSearchTimer (500 ms) triggers auto-add behaviour — completely
	 *      separate from display.
	 */
	function handleSearchInput(event) {
		const value = event.target.value

		// Guard: ignore stale empty events after search was already cleared
		if (!value && !itemStore.searchTerm) {
			return
		}

		// Typed by hand if any character came slower than a scanner sends them
		const now = Date.now()
		typedByHand = itemStore.searchTerm ? typedByHand || now - lastInputAt > SCANNER_CHAR_GAP_MS : false
		lastInputAt = now

		itemStore.setSearchTerm(value)

		clearAutoSearchTimer()

		// Auto-add: 500 ms after scanner-speed input stops, look the barcode up.
		// Typed text stays a search: no auto-add, banner or beep (P2 #10).
		if (autoAddEnabled.value && !typedByHand && value.trim().length > 0) {
			autoSearchTimer = setTimeout(() => {
				const barcode = searchInputRef.value?.value?.trim() || itemStore.searchTerm?.trim()
				if (barcode) {
					itemStore.clearSearch()
					if (searchInputRef.value) searchInputRef.value.value = ""
					processBarcodeScan(barcode, true)
				}
			}, 500)
		}
	}

	/** Clicking the search input clears search + timer atomically. */
	function handleSearchClick() {
		clearSearchAndResetInput()
	}

	/**
	 * Queue a barcode scan for sequential processing.
	 *
	 * The barcode string is already captured (snapshotted) by the caller —
	 * it is never read from shared state here. The {@link QueuedMutex}
	 * ensures scans execute one at a time so every scan is resolved before
	 * the next begins, preventing double-adds and lost barcodes.
	 *
	 * Lookup: exact barcode match via `itemStore.searchByBarcode()`.
	 * An unknown barcode shows "not found"; any other failure (offline,
	 * server error, item not for sale) shows its actual reason.
	 *
	 * @param {string}  barcode      - Pre-captured barcode value
	 * @param {boolean} forceAutoAdd - When true, item is added without user click
	 */
	function processBarcodeScan(barcode, forceAutoAdd) {
		const shouldAutoAdd = forceAutoAdd || (scannerEnabled.value && autoAddEnabled.value)

		barcodeQueue.withLock(async () => {
			let item = null
			try {
				item = await itemStore.searchByBarcode(barcode)
			} catch (error) {
				if (error?.exc_type !== BARCODE_NOT_FOUND) {
					console.error("Barcode API error:", error)
					showScanError("failed", barcode, getLookupFailureReason(error))
					focusSearchInput()
					return
				}
			}

			if (item) {
				clearScanError()
				onItemFound(item, shouldAutoAdd)
			} else {
				// Note: we cannot fall back to filteredItems here because
				// clearSearch() was called before the API request, so
				// filteredItems would contain ALL cached items (not search results).
				showScanError("not_found", barcode)
				playBarcodeErrorBeep()
			}
			focusSearchInput()
		})
	}

	// ---- Toggles ----

	function toggleBarcodeScanner() {
		scannerEnabled.value = !scannerEnabled.value

		if (scannerEnabled.value) {
			autoAddEnabled.value = true
			focusSearchInput()
		} else {
			autoAddEnabled.value = false
		}
	}

	function toggleAutoAdd() {
		autoAddEnabled.value = !autoAddEnabled.value

		if (autoAddEnabled.value && !scannerEnabled.value) {
			scannerEnabled.value = true
		}

		if (!autoAddEnabled.value) {
			clearAutoSearchTimer()
		}

		if (autoAddEnabled.value) {
			focusSearchInput()
		}
	}

	// ---- Dialog-close watcher ----
	// Refocuses the search bar when all dialogs close (scanner/auto-add modes)
	const stopDialogWatcher = watch(isAnyDialogOpen, (isOpen, wasOpen) => {
		if (wasOpen && !isOpen && (scannerEnabled.value || autoAddEnabled.value)) {
			focusSearchInput()
		}
	})

	// Saved at once, so closing the till right after a toggle keeps it
	const stopSettingsWatcher = watch(
		[scannerEnabled, autoAddEnabled],
		([scanner, autoAdd]) => saveScannerSettings(scanner, autoAdd),
		{ flush: "sync" },
	)

	// ---- Global F4 listener ----
	// Capture phase, so F4 is handled before any focused field sees it
	onMounted(() => {
		window.addEventListener("keydown", handleGlobalKeyDown, true)
		unlockBarcodeBeep()
		if (scannerEnabled.value) focusSearchInput()
	})

	// ---- Cleanup ----
	function cleanup() {
		clearAutoSearchTimer()
		clearScanError()
		if (heldScan) clearTimeout(heldScan.timer)
		heldScan = null
		stopDialogWatcher()
		stopSettingsWatcher()
		window.removeEventListener("keydown", handleGlobalKeyDown, true)
	}

	onUnmounted(cleanup)

	return {
		// State
		searchInputRef,
		scannerEnabled,
		autoAddEnabled,
		scanError,

		// Event handlers
		handleSearchInput,
		handleKeyDown,
		handleSearchClick,
		dismissScanError: clearScanError,

		// Toggles
		toggleBarcodeScanner,
		toggleAutoAdd,

		// Utilities
		focusSearchInput,
		clearSearchAndResetInput,
		cleanup,
	}
}
