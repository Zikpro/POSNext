// @vitest-environment jsdom
import { flushPromises, mount } from "@vue/test-utils"
import { afterEach, beforeAll, describe, expect, it, vi } from "vitest"
import { defineComponent, h, nextTick, ref } from "vue"

vi.mock("frappe-ui", async () => {
	const { defineComponent, h } = await import("vue")
	return {
		createResource: () => ({
			submit: vi.fn(),
			fetch: vi.fn(),
			reload: vi.fn(),
			data: null,
			loading: false,
		}),
		Dialog: defineComponent({
			props: ["modelValue", "options"],
			setup:
				(_, { slots }) =>
				() =>
					h("div", [slots["body-content"]?.(), slots.actions?.()]),
		}),
		Button: defineComponent({
			setup:
				(_, { slots }) =>
				() =>
					h("button", slots.default?.()),
		}),
	}
})
vi.mock("@/utils/offline/items", () => ({
	getCachedVariants: vi.fn(),
	cacheItems: vi.fn(),
}))

import ItemSelectionDialog from "@/components/sale/ItemSelectionDialog.vue"
import { useSearchInput } from "@/composables/useSearchInput"

beforeAll(() => {
	globalThis.__ = (text, args = []) =>
		text.replace(/\{(\d+)\}/g, (_, i) => args[i])
})

// A one-unit item, as get_item_detail returns it: the stock unit is always listed
const ITEM = {
	item_code: "ITEM-A",
	item_name: "Item A",
	stock_uom: "Nos",
	rate: 2.5,
	price_list_rate: 2.5,
	item_uoms: [{ uom: "Nos", conversion_factor: 1 }],
}

let wrappers = []

afterEach(() => {
	for (const w of wrappers) w.unmount()
	wrappers = []
	vi.useRealTimers()
})

/** The unit dialog, open with its quantity field focused, on top of the sale screen's search bar. */
async function openUnitDialog() {
	vi.useFakeTimers()
	const searchHost = mount(
		defineComponent({
			setup() {
				const api = useSearchInput({
					itemStore: {
						searchTerm: "",
						clearSearch: vi.fn(),
						setSearchTerm: vi.fn(),
						searchByBarcode: vi.fn(),
					},
					onItemFound: vi.fn(),
					isAnyDialogOpen: ref(true),
				})
				return () => h("input", { ref: api.searchInputRef })
			},
		}),
		{ attachTo: document.body },
	)
	const dialog = mount(ItemSelectionDialog, {
		attachTo: document.body,
		props: { modelValue: false, item: ITEM, mode: "uom" },
		global: { mocks: { __: globalThis.__ } },
	})
	wrappers.push(searchHost, dialog)
	await dialog.setProps({ modelValue: true })
	await nextTick()
	vi.advanceTimersByTime(150)
	await flushPromises()
	const qty = dialog.find("input[type=number]").element
	expect(document.activeElement).toBe(qty)
	return { dialog, qty }
}

/** Keys as a browser delivers them: a key types only if its keydown was not prevented. */
async function press(target, keys) {
	for (const key of keys) {
		const event = new KeyboardEvent("keydown", {
			key,
			bubbles: true,
			cancelable: true,
		})
		target.dispatchEvent(event)
		if (!event.defaultPrevented && key.length === 1) {
			target.value += key
			target.dispatchEvent(new Event("input", { bubbles: true }))
		}
	}
	await flushPromises()
}

describe("unit dialog and a barcode scan (P1-10)", () => {
	it("a scan never becomes the quantity and never confirms the dialog", async () => {
		const { dialog, qty } = await openUnitDialog()

		await press(qty, ["F4", ..."5012345678900", "Enter"])

		expect(qty.value).toBe("1")
		expect(dialog.emitted("option-selected")).toBeUndefined()
	})

	it("a quantity typed by hand is still added with Enter", async () => {
		const { dialog, qty } = await openUnitDialog()
		qty.value = ""

		await press(qty, ["3", "Enter"])

		expect(dialog.emitted("option-selected")[0][0]).toMatchObject({
			uom: "Nos",
			quantity: 3,
		})
	})

	it("Enter checks the quantity like leaving the field does", async () => {
		const { dialog, qty } = await openUnitDialog()
		qty.value = "2.7"
		qty.dispatchEvent(new Event("input", { bubbles: true }))

		await press(qty, ["Enter"])

		expect(dialog.emitted("option-selected")[0][0].quantity).toBe(3)
	})
})
