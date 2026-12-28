import logging
import re
from decimal import Decimal
from collections import Counter
from collections.abc import Mapping, MutableMapping
from typing import Any

from playwright.sync_api import TimeoutError as PlaywrightTimeoutError

from app.v1.modules.bot.base_page import BasePage
from app.v1.modules.bot.config import DEBUG
from app.v1.modules.bot.pricing_fetch.psv_api import PsvApi

logger = logging.getLogger(__name__)


class InvalidStockSearchError(Exception):
    pass


class JobDetailsTab(BasePage):
    CHARGE_SEARCH_TIMEOUT_MS = 3000
    # Charge tree the Add Charge modal loads; each charge node carries its
    # pricing "method" ("Ask" = Always Ask, price typed in by hand).
    CHARGE_DEFINITIONS_PATH = "invoice/chargeDefinitions?filterDisableCommands=true"
    # Always Ask charges tried for a manual amended charge before giving up.
    MAX_ASK_CHARGE_CANDIDATES = 5
    LAMINATE_COPY_QUANTITY_CHARGES = (
        "Laminate 12 x 18",
        "Laminate 8.5 x 11",
        "Laminate 8.5 x 14",
        "Laminate 11 x 17",
    )
    JOB_DETAILS_TAB = "xpath=//li[@role='tab' and .//span[normalize-space()='Job Details']]"
    # PrintSmith wraps these description/notes textareas in an
    # <app-expandable-textarea name="..."> component on some screens — the
    # inner <textarea> itself then carries NO name attribute at all, only
    # the wrapper does (confirmed live). Older screens still render the
    # name directly on the <textarea>. Match either so this keeps working
    # regardless of which one PrintSmith renders.
    JOB_DESCRIPTION_INPUT = (
        "xpath=//textarea[@name='digital-descriptionField'] | "
        "//app-expandable-textarea[@name='digital-descriptionField']//textarea"
    )
    SUBLET_DESCRIPTION_INPUT = (
        "xpath=//textarea[@name='outside-descriptionField'] | "
        "//app-expandable-textarea[@name='outside-descriptionField']//textarea"
    )
    SUBLET_NOTES_INPUT = (
        "xpath=//textarea[@name='outside-jobnotesField'] | "
        "//app-expandable-textarea[@name='outside-jobnotesField']//textarea"
    )
    SUBLET_VENDOR_LABEL = (
        "xpath=//label[contains(@class,'dot-form__label') and normalize-space()='Vendor']"
    )
    STOCK_PICKER_BUTTON = "xpath=//a[@ptooltip='Stock Picker']"
    STOCK_CONFIRM_BUTTON = "xpath=//button[@name='save_stock_details']"
    STOCK_CANCEL_BUTTON = "xpath=//button[@name='cancel_stock_details']"
    # "Reset" button in the modal's Group/Type filter header — clears a
    # stale Group/Type filter left over from a previous stock search that
    # could otherwise hide the stock we're about to search for.
    STOCK_RESET_FILTER_BUTTON = (
        "xpath=//div[contains(@class,'stock_picker_header')]"
        "//button[.//span[normalize-space()='Reset']]"
    )
    # stock_attributes key -> Stock Picker column header labels. The column
    # positions change with the user's "Customize Columns" setting and a
    # hidden column has no filter cell, so filters are found by header text
    # and skipped when the column isn't shown.
    STOCK_ATTRIBUTE_COLUMNS = {
        "weight": ("weight",),
        "thickness": ("thickness", "caliper"),
        "color": ("color",),
        "finish": ("finish",),
        "parent_size": ("parent size", "size"),
    }
    # stock_attributes key -> checkbox label in the "Customize Columns"
    # overlay, used to show a column some tenants hide (e.g. Weight/Size).
    STOCK_ATTRIBUTE_COLUMN_OPTIONS = {
        "weight": "Weight",
        "thickness": "Thickness",
        "color": "Color",
        "finish": "Finish",
        "parent_size": "Size",
    }
    STOCK_CUSTOMIZE_COLUMNS_BUTTON = (
        "xpath=//div[contains(@class,'stock_picker_header')]"
        "//button[normalize-space()='Customize Columns']"
    )
    # PrimeNG overlay appended to <body> when Customize Columns is clicked.
    STOCK_COLUMNS_OVERLAY = "css=div.ui-overlaypanel:visible"
    # How long a newly shown column may take to render its filter cell.
    STOCK_COLUMN_SHOWN_TIMEOUT_MS = 10000
    # Kendo string filters apply after a short debounce.
    STOCK_FILTER_SETTLE_MS = 1000
    # How long Confirm may stay disabled after the row click before the
    # Playwright-click fallback on that row is tried.
    STOCK_CONFIRM_ENABLED_TIMEOUT_MS = 15000
    # Text of the stock row last clicked in the Stock Picker, for the
    # Confirm fallback.
    _last_stock_row_text: str = ""
    CHARGES_MODAL = "xpath=//div[@id='charges_popup']"
    CHARGES_SEARCH_INPUT = (
        "xpath=//div[@id='charges_popup']"
        "//kendo-combobox[@name='search_combo']//input[contains(@class,'k-input')]"
    )
    ADD_CHARGES_BUTTON = (
        "xpath=//div[@id='charges_popup']//input[@name='save_' and @value='Add Charge']"
    )
    CHARGES_SAVE_BUTTON = "xpath=//input[@name='save_charges' and @value='Done']"
    ADD_JOB_CHARGE_BUTTON = "xpath=//a[@name='add_job_charge_btn']"
    QTY_INPUT = "#qty-label-ctext"
    SUBLET_QTY_INPUT = "xpath=//input[@name='qty-label-ctext']"
    SUBLET_UNIT_COST_INPUT = "xpath=//input[@name='unit_cost']"
    SUBLET_TOTAL_COST_INPUT = "xpath=//input[@name='total_cost']"
    SUBLET_MARKUP_INPUT = "xpath=//input[@name='markup']"
    CHARGES_ONLY_DESCRIPTION_INPUT = (
        "xpath=//textarea[@name='charges-descriptionField'] | "
        "//app-expandable-textarea[@name='charges-descriptionField']//textarea"
    )
    CHARGES_ONLY_PRICE_INPUT = "xpath=//input[@name='price-label-text']"
    CHARGES_ONLY_QTY_INPUT = "xpath=//input[@name='qty-label-ctext']"
    # Multi-Part: a container job holding one or more "parts", each filled
    # in on a separate "Job Parts" tab that appears once a part is added.
    # "Add Part" shares the same name attribute PrintSmith already uses for
    # the ordinary "Add Job Charges" button (ADD_JOB_CHARGE_BUTTON above) —
    # scoped to .multipart-part-container to avoid colliding with it.
    MULTIPART_ADD_PART_BUTTON = (
        "xpath=//div[contains(@class,'multipart-part-container')]"
        "//a[@name='add_job_charge_btn']"
    )
    MULTIPART_DESCRIPTION_INPUT = (
        "xpath=//textarea[@name='multipart-descriptionField'] | "
        "//app-expandable-textarea[@name='multipart-descriptionField']//textarea"
    )
    MULTIPART_NOTES_INPUT = (
        "xpath=//textarea[@name='multipart-jobnotesField'] | "
        "//app-expandable-textarea[@name='multipart-jobnotesField']//textarea"
    )
    JOB_PARTS_TAB = "xpath=//li[@role='tab' and .//span[normalize-space()='Job Parts']]"

    def _debug(self, message: str) -> None:
        if DEBUG:
            print(f"[PrintSmith][JobDetailsTab] {message}")
        logger.info(message)

    def wait_until_active(self, job_method: str = "") -> None:
        self._debug("Waiting for Job Details tab to become active")
        self.wait_for_visible(self.JOB_DETAILS_TAB)
        self.page.wait_for_function(
            """() => {
                const tabs = Array.from(document.querySelectorAll("li[role='tab']"));
                const target = tabs.find(t => (t.innerText || "").includes("Job Details"));
                return !!target && target.getAttribute("aria-selected") === "true";
            }""",
            timeout=self._timeout_ms,
        )
        self.page.wait_for_load_state("domcontentloaded", timeout=self._timeout_ms)
        if (job_method or "").strip().lower().startswith("sublet"):
            self.wait_for_visible(self.SUBLET_DESCRIPTION_INPUT)
        else:
            self.wait_for_visible(self.STOCK_PICKER_BUTTON)

    def wait_until_charges_only_active(self) -> None:
        self._debug("Waiting for Charges Only Job Details tab to become active")
        self.wait_for_visible(self.JOB_DETAILS_TAB)
        self.page.wait_for_function(
            """() => {
                const tabs = Array.from(document.querySelectorAll("li[role='tab']"));
                const target = tabs.find(t => (t.innerText || "").includes("Job Details"));
                return !!target && target.getAttribute("aria-selected") === "true";
            }""",
            timeout=self._timeout_ms,
        )
        self.page.wait_for_load_state("domcontentloaded", timeout=self._timeout_ms)
        self.wait_for_visible(self.CHARGES_ONLY_DESCRIPTION_INPUT)
        self.wait_for_visible(self.CHARGES_ONLY_PRICE_INPUT)
        self.wait_for_visible(self.CHARGES_ONLY_QTY_INPUT)

    def fill_charges_only_job(self, charge: Any) -> None:
        charge_data = self._normalize_other_charge(charge)
        self._debug(f"Filling Charges Only job: {charge_data}")

        self._fill_charges_only_field(
            self.CHARGES_ONLY_DESCRIPTION_INPUT,
            charge_data["charge_name"],
            "description",
        )
        self._fill_charges_only_field(
            self.CHARGES_ONLY_QTY_INPUT,
            charge_data["quantity"],
            "quantity",
        )
        self._fill_charges_only_field(
            self.CHARGES_ONLY_PRICE_INPUT,
            charge_data["price"],
            "price",
        )

        # A Charges Only job can also carry its own job_charges list (e.g.
        # a Multi-Part part with job_method "Charges Only") — add them via
        # the same shared Add New Charges modal configure_price_breakup
        # already uses for every other job method.
        job_charges = charge.get("job_charges") if isinstance(charge, Mapping) else None
        if not job_charges:
            return
        self._debug(f"Adding {len(job_charges)} job charge(s) to this Charges Only job")
        copies_quantity = self._quantity_text(
            charge.get("copies_quantity") if isinstance(charge, Mapping) else None
        )
        self._add_new_job_charges(job_charges, copies_quantity=copies_quantity)

    def wait_until_multipart_active(self) -> None:
        self._debug("Waiting for Multi-Part Job Details tab to become active")
        self.wait_for_visible(self.JOB_DETAILS_TAB)
        self.page.wait_for_function(
            """() => {
                const tabs = Array.from(document.querySelectorAll("li[role='tab']"));
                const target = tabs.find(t => (t.innerText || "").includes("Job Details"));
                return !!target && target.getAttribute("aria-selected") === "true";
            }""",
            timeout=self._timeout_ms,
        )
        self.page.wait_for_load_state("domcontentloaded", timeout=self._timeout_ms)
        self.wait_for_visible(self.MULTIPART_ADD_PART_BUTTON)

    def fill_multipart_container(self, data: Mapping[str, Any]) -> None:
        """Fill the Multi-Part job's own description/notes — distinct from
        any individual part's description, which is filled separately once
        on the Job Parts tab (see add_part / the per-part fill methods).
        """
        description = str(data.get("description") or "").strip()
        if description:
            self._debug(f"Filling Multi-Part container description: {description}")
            self.wait_for_spinner_to_disappear()
            desc_loc = self._loc(self.MULTIPART_DESCRIPTION_INPUT).first
            desc_loc.wait_for(state="visible", timeout=self._timeout_ms)
            desc_loc.fill(description)

        notes = str(data.get("notes") or "").strip()
        if notes:
            self._debug(f"Filling Multi-Part container notes: {notes}")
            notes_loc = self._loc(self.MULTIPART_NOTES_INPUT).first
            notes_loc.wait_for(state="visible", timeout=self._timeout_ms)
            notes_loc.fill(notes)

    def remove_all_parts(self) -> None:
        """Remove every existing part from the Job Parts grid (jobparts_grid,
        on the Job Details tab) — used when updating an existing Multi-Part
        job so old parts don't linger alongside freshly-added ones.
        Mirrors EstimatedSummaryTab.remove_all_items()'s exact delete +
        "Are you sure you want to delete the Job: X.Y?" confirm-dialog
        loop, scoped to this grid instead of the top-level Estimate Summary
        table (confirmed live: deleting a part uses the identical
        .ui-confirmdialog.ui-dialog / "Yes" button pattern).
        """
        self.wait_for_spinner_to_disappear()
        self._debug("Removing all existing parts from Job Parts grid")

        max_removals = 50  # safety limit to prevent infinite loops
        removed = 0

        for _ in range(max_removals):
            has_items = self.page.evaluate(
                """() => {
                    const grid = document.querySelector("p-treetable[name='jobparts_grid']");
                    if (!grid) return false;
                    return !!grid.querySelector('tbody.ui-treetable-tbody span[name="delete_item"]');
                }"""
            )
            if not has_items:
                self._debug(f"No more parts to remove (total removed: {removed})")
                break

            self.page.evaluate(
                """() => {
                    const grid = document.querySelector("p-treetable[name='jobparts_grid']");
                    const btn = grid && grid.querySelector(
                        'tbody.ui-treetable-tbody span[name="delete_item"]'
                    );
                    if (btn) btn.click();
                }"""
            )

            self.page.wait_for_function(
                """() => {
                    const dialog = document.querySelector('.ui-confirmdialog.ui-dialog');
                    if (!dialog) return false;
                    const style = window.getComputedStyle(dialog);
                    return style.display !== 'none'
                        && style.visibility !== 'hidden'
                        && parseFloat(style.opacity || '1') > 0;
                }""",
                timeout=self._timeout_ms,
            )

            self.page.evaluate(
                """() => {
                    const dialog = document.querySelector('.ui-confirmdialog.ui-dialog');
                    if (!dialog) return;
                    const yesBtn = Array.from(
                        dialog.querySelectorAll('button[pbutton] .ui-button-text')
                    ).find(b => (b.textContent || '').trim() === 'Yes');
                    if (yesBtn) yesBtn.click();
                }"""
            )
            removed += 1
            self._debug(f"Removed part #{removed}")

            self.page.wait_for_function(
                """() => {
                    const dialog = document.querySelector('.ui-confirmdialog.ui-dialog');
                    if (!dialog) return true;
                    const style = window.getComputedStyle(dialog);
                    return style.display === 'none'
                        || style.visibility === 'hidden'
                        || parseFloat(style.opacity || '0') === 0;
                }""",
                timeout=self._timeout_ms,
            )
            self.wait_for_spinner_to_disappear()

        self._debug(f"Finished removing parts. Total removed: {removed}")

    def add_part(self, part_job_method: str) -> None:
        """Click "Add Part", pick the new part's own job method (reusing
        NewEstimatePage's generic job-method button-group selector — no
        customer re-selection needed, matching how adding a normal job to
        an existing estimate already skips that step), then switch to the
        Job Parts tab where that part's fields get filled in.

        "Add Part" lives on the Job Details tab, but finishing a previous
        part leaves us sitting on the Job Parts tab — switch back to Job
        Details first (confirmed live: without this, the second and later
        parts silently fail to populate since the button isn't there to
        find). A no-op if we're already on Job Details (e.g. for part 1).
        """
        from app.v1.modules.bot.pages.new_estimate_page import NewEstimatePage

        self._debug(f"Adding Multi-Part part with job method: {part_job_method}")
        self.wait_for_spinner_to_disappear()
        self.click(self.JOB_DETAILS_TAB)
        self.wait_for_spinner_to_disappear()

        add_part_count = self._loc(self.MULTIPART_ADD_PART_BUTTON).count()
        self._debug(
            f"Add Part button match count: {add_part_count} (URL: {self.page.url})"
        )
        if add_part_count == 0:
            raise RuntimeError(
                "Multi-Part 'Add Part' button not found "
                f"(selector={self.MULTIPART_ADD_PART_BUTTON!r}, URL={self.page.url})"
            )
        self.click(self.MULTIPART_ADD_PART_BUTTON)
        self._debug(f"Add Part clicked. URL now: {self.page.url}")
        self.wait_for_spinner_to_disappear()

        new_estimate_page = NewEstimatePage(self.page, self.timeout)
        new_estimate_page._select_job_method(part_job_method)
        self._debug(
            f"Job method '{part_job_method}' selected for this part. "
            f"URL now: {self.page.url}"
        )
        self.wait_for_spinner_to_disappear()

        self.wait_for_visible(self.JOB_PARTS_TAB)
        self.click(self.JOB_PARTS_TAB)
        self.wait_for_spinner_to_disappear()
        self._debug(f"Switched to Job Parts tab. URL now: {self.page.url}")

    def wait_until_job_parts_active(self, job_method: str = "") -> None:
        self._debug("Waiting for Job Parts tab to become active")
        self.wait_for_visible(self.JOB_PARTS_TAB)
        self.page.wait_for_function(
            """() => {
                const tabs = Array.from(document.querySelectorAll("li[role='tab']"));
                const target = tabs.find(t => (t.innerText || "").includes("Job Parts"));
                return !!target && target.getAttribute("aria-selected") === "true";
            }""",
            timeout=self._timeout_ms,
        )
        self.page.wait_for_load_state("domcontentloaded", timeout=self._timeout_ms)
        method_key = (job_method or "").strip().lower()
        if method_key.startswith("sublet"):
            self.wait_for_visible(self.SUBLET_DESCRIPTION_INPUT)
        elif method_key == "charges only":
            self.wait_for_visible(self.CHARGES_ONLY_DESCRIPTION_INPUT)
        else:
            self.wait_for_visible(self.STOCK_PICKER_BUTTON)

    def select_stock_from_picker(self, data: Mapping[str, Any]) -> None:
        # Keep the term exactly as sent: PSV's Stock Name filter matches
        # literally, so collapsing a double space finds nothing.
        stock_search_term = data.get("stock_search_term") or "gpa"
        if not stock_search_term.strip():
            self._debug("No stock search term provided; skipping stock picker")
            return

        self._open_stock_picker()
        # A hidden attribute column has no filter, which would let PSV's
        # default variant win (e.g. 80# instead of 100 lb Gloss Cover).
        self._show_stock_attribute_columns(data.get("stock_attributes"))
        # Filters left over from a previous stock search would otherwise
        # narrow this one.
        self._clear_stock_attribute_filters()
        self._search_stock(stock_search_term)
        if self._apply_stock_attribute_filters(data.get("stock_attributes")):
            if self._click_matching_stock_row(stock_search_term):
                self._confirm_stock_selection()
                return
            self._debug(
                "No stock matches the stock attributes; searching by stock name only"
            )
            self._clear_stock_attribute_filters()
            self._search_stock(stock_search_term)
        self._select_matching_stock_row(stock_search_term)
        self._confirm_stock_selection()

    def fill_job_description(self, data: Mapping[str, str], job_method: str = "") -> None:
        description = str(data.get("description") or "").strip()
        if not description:
            self._debug("No job description provided; skipping description field")
            return

        self._debug("Filling job description before opening Stock Picker")
        self.wait_for_spinner_to_disappear()

        if (job_method or "").strip().lower().startswith("sublet"):
            description_loc = self._loc(self.SUBLET_DESCRIPTION_INPUT).first
        else:
            description_loc = self._loc(self.JOB_DESCRIPTION_INPUT).first

        description_loc.wait_for(state="visible", timeout=self._timeout_ms)
        description_loc.fill(description)
        self.page.evaluate(
            """(value) => {
                const wrapper = document.querySelector("app-expandable-textarea[name='digital-descriptionField']");
                const field = wrapper
                    ? wrapper.querySelector("textarea")
                    : document.querySelector("textarea[name='digital-descriptionField']");
                if (!field) return false;
                field.value = value;
                field.dispatchEvent(new Event("input", { bubbles: true }));
                field.dispatchEvent(new Event("change", { bubbles: true }));
                return true;
            }""",
            description,
        )
        self.wait_for_spinner_to_disappear()

    def select_vendor(self, vendor_name: str) -> None:
        """Select a vendor from the Kendo dropdownlist on the Sublet form.

        The site's type-to-search on this dropdown is unreliable, so instead of
        typing we open the list and click the matching option directly in the
        DOM (exact -> startsWith -> includes), mirroring the approach used for
        job method selection.

        Does NOT raise on a bad/missing vendor; it just logs a debug message so
        the rest of the job keeps running.
        """
        normalized_vendor = " ".join((vendor_name or "").split()).strip()
        if not normalized_vendor:
            self._debug("Vendor name not selected: no vendor name provided")
            return

        self._debug(f"Selecting vendor: {normalized_vendor}")
        self.wait_for_spinner_to_disappear()

        # 1) Open the dropdown so Kendo renders the option list.
        opened = self.page.evaluate(
            """() => {
                const dropdown = document.querySelector("kendo-dropdownlist[name='vendor']");
                if (!dropdown) return false;
                const opener = dropdown.querySelector(".k-input, .k-select, .k-dropdown-wrap")
                    || dropdown;
                opener.scrollIntoView({ block: "center" });
                opener.click();
                return true;
            }"""
        )
        if not opened:
            self._debug(f"Vendor name not selected: dropdown not found for '{normalized_vendor}'")
            return

        # 2) Wait for the option list to render (Kendo appends it to <body>).
        try:
            self.page.wait_for_function(
                """() => {
                    const items = Array.from(document.querySelectorAll(
                        ".k-animation-container [role='listbox'] li.k-item, "
                        + ".k-animation-container li.k-item, "
                        + ".k-list [role='option'], .k-list li.k-item"
                    )).filter(node => {
                        const style = window.getComputedStyle(node);
                        return style.display !== "none" && style.visibility !== "hidden" && node.offsetParent !== null;
                    });
                    return items.length > 0;
                }""",
                timeout=self._timeout_ms,
            )
        except PlaywrightTimeoutError:
            self._debug(f"Vendor name not selected: option list did not render for '{normalized_vendor}'")
            return

        # 3) Match the option by normalized text and click it directly.
        selected = self.page.evaluate(
            """(vendorName) => {
                const normalize = value => (value || "")
                    .replace(/\\s+/g, " ")
                    .trim()
                    .toLowerCase();
                const target = normalize(vendorName);

                const items = Array.from(document.querySelectorAll(
                    ".k-animation-container [role='listbox'] li.k-item, "
                    + ".k-animation-container li.k-item, "
                    + ".k-list [role='option'], .k-list li.k-item"
                )).filter(node => {
                    const style = window.getComputedStyle(node);
                    return style.display !== "none" && style.visibility !== "hidden" && node.offsetParent !== null;
                });
                if (!items.length) return false;

                const entries = items.map(node => ({
                    node,
                    text: normalize(node.innerText || node.textContent || "")
                })).filter(entry => entry.text);

                let match = entries.find(e => e.text === target)
                    || entries.find(e => e.text.startsWith(target))
                    || entries.find(e => e.text.includes(target))
                    || null;
                if (!match) return false;

                match.node.scrollIntoView({ block: "center" });
                match.node.click();
                return true;
            }""",
            normalized_vendor,
        )
        if not selected:
            self._debug(f"Vendor name not selected: no matching option for '{normalized_vendor}'")
            # Close the open dropdown so it doesn't block later steps.
            self.page.keyboard.press("Escape")
            self.wait_for_spinner_to_disappear()
            return
        self.wait_for_spinner_to_disappear()

    def configure_price_breakup(self, data: Mapping[str, str]) -> None:
        quantity = str(data.get("price_breakup_quantity") or "").strip()
        job_charges = data.get("job_charges") or []
        copies_quantity = self._quantity_text(data.get("copies_quantity"))

        if quantity:
            self._debug(f"Setting Price Breakup quantity: {quantity}")
            qty_loc = self._loc(self.QTY_INPUT).first
            qty_loc.wait_for(state="visible", timeout=self._timeout_ms)
            qty_loc.select_text()
            qty_loc.fill(quantity)
            qty_loc.press("Enter")
            self.wait_for_spinner_to_disappear()

            captured_copies_quantity = self.get_copies_quantity()
            if captured_copies_quantity:
                copies_quantity = captured_copies_quantity
                if isinstance(data, MutableMapping):
                    data["copies_quantity"] = captured_copies_quantity

        amended_charges = data.get("amended_charges") or []
        if not job_charges and not amended_charges:
            self._debug("No charges provided; skipping charges modal")
            return

        self._add_new_job_charges(
            job_charges,
            copies_quantity=copies_quantity,
            amended_charges=amended_charges,
        )

    def fill_sublet_notes(self, notes: Any) -> None:
        """Fill the Sublet form's own Notes field (separate from Description)."""
        notes = str(notes or "").strip()
        if not notes:
            self._debug("Sublet: no notes provided; skipping Notes field")
            return
        self._debug(f"Sublet: setting notes: {notes}")
        self.wait_for_spinner_to_disappear()
        notes_loc = self._loc(self.SUBLET_NOTES_INPUT).first
        notes_loc.wait_for(state="visible", timeout=self._timeout_ms)
        notes_loc.fill(notes)
        self.wait_for_spinner_to_disappear()

    def sublet_price_breakup(self, data: Mapping[str, Any]) -> None:
        """Fill the Sublet price breakup from the payload's "sublet" block:
        quantity, then cost, then markup, then the job charges.

        - price_breakup_quantity: integer, into Quantity
        - sublet.unit_cost, when given, into Unit Cost
        - sublet.total_cost, when given, into Total Cost (after Unit Cost,
          so the backend's total is what stays when both are sent)
        - sublet.markup: typed into Markup as sent, e.g. 2 -> 2.00
          (left at PSV's default when not sent)
        """
        sublet = data.get("sublet") or {}
        quantity = self._sublet_int_text(data.get("price_breakup_quantity"))
        unit_cost = self._sublet_decimal_text(sublet.get("unit_cost"))
        total_cost = self._sublet_decimal_text(sublet.get("total_cost"))
        markup = self._sublet_decimal_text(sublet.get("markup"))

        if quantity:
            self._set_sublet_field(self.SUBLET_QTY_INPUT, quantity, "quantity")
        else:
            self._debug("Sublet: no quantity provided; skipping quantity field")

        if unit_cost:
            self._set_sublet_field(self.SUBLET_UNIT_COST_INPUT, unit_cost, "unit cost")
        else:
            self._debug("Sublet: no unit cost provided; skipping Unit Cost field")

        if total_cost:
            self._set_sublet_field(self.SUBLET_TOTAL_COST_INPUT, total_cost, "total cost")
        else:
            self._debug("Sublet: no total cost provided; skipping Total Cost field")

        if markup:
            self._set_sublet_field(self.SUBLET_MARKUP_INPUT, markup, "markup")
        else:
            self._debug("Sublet: no markup provided; leaving PSV's default markup")

        job_charges = data.get("job_charges") or []
        amended_charges = data.get("amended_charges") or []
        copies_quantity = self._quantity_text(data.get("copies_quantity"))
        if not job_charges and not amended_charges:
            self._debug("No charges provided; skipping charges modal")
            return

        self._add_new_job_charges(
            job_charges,
            copies_quantity=copies_quantity,
            amended_charges=amended_charges,
        )

    def _set_sublet_field(self, selector: str, value: str, field_name: str) -> None:
        self._debug(f"Sublet: setting {field_name}: {value}")
        field_loc = self._loc(selector).first
        field_loc.wait_for(state="visible", timeout=self._timeout_ms)
        field_loc.click()
        field_loc.fill("")
        field_loc.fill(value)
        field_loc.press("Enter")
        self.wait_for_spinner_to_disappear()

    def _sublet_decimal_text(self, value: Any) -> str:
        text = str(value if value is not None else "").replace(",", "").strip()
        if not text:
            return ""
        try:
            return f"{float(text):.2f}"
        except (ValueError, TypeError):
            self._debug(f"Sublet: could not parse decimal from '{value}'; using raw value")
            return text

    def _sublet_int_text(self, value: Any) -> str:
        text = str(value if value is not None else "").replace(",", "").strip()
        if not text:
            return ""
        try:
            return str(int(float(text)))
        except (ValueError, TypeError):
            self._debug(f"Sublet: could not parse integer from '{value}'; using raw value")
            return text

    def select_bleed(self) -> None:
        self._debug("Selecting bleed option via paper-calculator icon")
        self.wait_for_spinner_to_disappear()
        self.page.locator("span.dot-paper-calculator-icon").first.click()
        self.wait_for_spinner_to_disappear()

        self._debug("Activating Bleed popup")

        find_bleed_switch_js = """() => {
            const isVisible = el => !!el && el.getClientRects().length > 0;
            const switches = Array.from(document.querySelectorAll("label[name='bleed_toggle_label']"));
            let label = switches.find(isVisible);
            if (!label) {
                const texts = Array.from(document.querySelectorAll("label, span"))
                    .filter(el => isVisible(el) && (el.textContent || "").trim().toLowerCase() === "bleed");
                for (const text of texts) {
                    let node = text.parentElement;
                    while (node && node !== document.body && !node.querySelector(".dot-switch-slider")) {
                        node = node.parentElement;
                    }
                    if (node && node !== document.body) {
                        label = node.querySelector(".dot-switch-slider").closest("label") || node;
                        break;
                    }
                }
            }
            if (!label) return null;
            return {
                input: label.querySelector("input[type='checkbox']"),
                slider: label.querySelector(".dot-switch-slider"),
            };
        }"""
        self.page.wait_for_function(
            f"() => !!({find_bleed_switch_js})()",
            timeout=self._timeout_ms,
        )
        self._debug("Activating Bleed slider")
        state = self.page.evaluate(
            f"""() => {{
                const found = ({find_bleed_switch_js})();
                if (!found) return "not_found";
                const {{ input, slider }} = found;
                if (input && input.checked) return "already_active";
                if (input) input.click();
                else if (slider) slider.click();
                else return "not_found";
                return "activated";
            }}"""
        )
        if state == "not_found":
            self._debug("Bleed slider not found; skipping")
        elif state == "already_active":
            self._debug("Bleed already active; leaving it on")

        self._debug("Clicking Confirm after enabling bleed")
        self.wait_for_spinner_to_disappear()
        confirm_loc = self.page.locator("span", has_text="Confirm").first
        confirm_loc.wait_for(state="visible", timeout=self._timeout_ms)
        confirm_loc.click()
        self.wait_for_spinner_to_disappear()

    def select_sides(self, sides: str) -> None:
        raw_sides = "" if sides is None else str(sides)
        self._debug(f"Sides: user provided value='{raw_sides}'")
        sides = raw_sides.strip().lower()
        if sides not in ("simplex", "duplex"):
            self._debug(f"Sides: invalid or empty normalized value='{sides}'; skipping")
            return

        self._debug(f"Sides: selecting normalized value='{sides}'")
        self.wait_for_spinner_to_disappear()

        if sides == "simplex":
            btn = self.page.locator("button[kendobutton] span", has_text="Simplex").first
        else:
            btn = self.page.locator("button[kendobutton] span", has_text="Duplex").first

        btn.wait_for(state="visible", timeout=self._timeout_ms)
        self._debug(f"Sides: button visible for value='{sides}', clicking")
        btn.click()
        self.wait_for_spinner_to_disappear()
        self._debug(f"Sides: completed for value='{sides}'")

    def get_copies_quantity(self) -> str:
        self._debug("Reading Copies quantity from Job Details")
        self.wait_for_spinner_to_disappear()

        try:
            copies = self.page.wait_for_function(
                """() => {
                    const normalizeText = node => (
                        node?.innerText || node?.textContent || ""
                    ).replace(/\\s+/g, " ").trim().toLowerCase();

                    const isVisible = el => {
                        if (!el) return false;
                        const style = window.getComputedStyle(el);
                        return (
                            style.display !== "none" &&
                            style.visibility !== "hidden" &&
                            el.getClientRects().length > 0
                        );
                    };

                    const normalizeValue = value => String(value || "").replace(/,/g, "").trim();
                    const valueFor = input => normalizeValue(
                        input.value ||
                        input.getAttribute("value") ||
                        input.getAttribute("ng-reflect-model") ||
                        input.getAttribute("data-value") ||
                        ""
                    );
                    const isPositiveQuantity = value => {
                        const normalized = normalizeValue(value);
                        if (!normalized) return false;
                        const numeric = Number(normalized);
                        return Number.isFinite(numeric) && numeric > 0;
                    };

                    const rows = Array.from(document.querySelectorAll(".row, .dot-formgroup, .dot-form__row"))
                        .filter(row => Array.from(row.querySelectorAll("label"))
                            .some(label => normalizeText(label) === "copies"));

                    const rowInputs = rows.flatMap(row => Array.from(
                        row.querySelectorAll("input[name='copies'].for-copies-press, input[name='copies']")
                    ));
                    const fallbackInputs = Array.from(document.querySelectorAll(
                        "input[name='copies'].for-copies-press, input[name='copies']"
                    ));

                    const candidates = [...rowInputs, ...fallbackInputs].filter((input, index, inputs) =>
                        inputs.indexOf(input) === index && isVisible(input)
                    );

                    const positiveInput = candidates.find(input => isPositiveQuantity(valueFor(input)));
                    if (!positiveInput) return false;

                    return valueFor(positiveInput);
                }""",
                timeout=10000,
            ).json_value()
        except Exception as exc:
            self._debug(f"Copies quantity field could not be read; skipping: {exc}")
            return ""

        copies_text = self._quantity_text(copies)

        if copies_text:
            self._debug(f"Copies quantity captured: {copies_text}")
        else:
            self._debug("Copies quantity is empty or unavailable")

        return copies_text

    def add_size(self, size: str) -> None:
        size = (size or "").strip()
        if not size:
            self._debug("No size provided; skipping Finish Size field set default value of PSV")
            return

        self._debug(f"Setting Finish Size: {size}")
        self.wait_for_spinner_to_disappear()

        size_input = self.page.locator(
            "label.dot-form__label:has-text('Finish Size') ~ * input.k-input, "
            "label.dot-form__label:has-text('Finish Size') + * input.k-input"
        ).first
        size_input.wait_for(state="visible", timeout=self._timeout_ms)
        size_input.click()
        size_input.fill("")
        size_input.fill(size)
        size_input.press("Enter")
        self.wait_for_spinner_to_disappear()

    def add_notes(self, notes: str) -> None:
        notes = (notes or "").strip()
        if not notes:
            self._debug("No notes provided; skipping description field")
            return

        self._debug(f"Adding notes to Description field: {notes}")
        appended = self.page.evaluate(
            """(notes) => {
                // Find the label with text "Description"
                const label = Array.from(document.querySelectorAll("label.dot-form__label"))
                    .find(el => (el.innerText || el.textContent || "").trim() === "Description");
                if (!label) return false;

                // Look for textarea in the sibling or parent row
                const row = label.closest(".dot-form__row, .row, .form-group, div") || label.parentElement;
                const field = row
                    ? (row.querySelector("textarea") || row.querySelector("input[type='text']"))
                    : null;
                if (!field) return false;

                // Append with blank line + "Notes:" heading + notes text
                const existing = (field.value || "").trimEnd();
                const separator = existing ? "\\n\\n" : "";
                field.value = existing + separator + "Notes:\\n" + notes;

                // Trigger Angular/React change detection
                field.dispatchEvent(new Event("input", { bubbles: true }));
                field.dispatchEvent(new Event("change", { bubbles: true }));
                return true;
            }""",
            notes,
        )

        if not appended:
            self._debug("Description field not found; notes were not added")
        else:
            self.wait_for_spinner_to_disappear()

    # ------------------------------------------------------------------
    # Stock picker internals
    # ------------------------------------------------------------------

    def _open_stock_picker(self) -> None:
        self._debug("Opening Stock Picker modal")
        self.wait_for_spinner_to_disappear()
        self.click(self.STOCK_PICKER_BUTTON)
        self._wait_for_stock_confirm_button_visible()
        self._wait_for_stock_name_filter_input()
        self._clear_stock_group_filter()

    def _clear_stock_group_filter(self) -> None:
        """Clear the modal's Group/Type filter (the "Reset" button) before
        searching — a stale filter left over from a previous stock search
        can otherwise hide the stock we're about to search for.
        """
        self._debug("Clearing Stock Picker group/type filter")
        reset_loc = self._loc(self.STOCK_RESET_FILTER_BUTTON).first
        if reset_loc.count() == 0:
            self._debug("Stock Picker Reset button not found; skipping")
            return
        reset_loc.click(timeout=self._timeout_ms)
        self.wait_for_spinner_to_disappear()

    def _search_stock(self, term: str) -> None:
        self._debug(f"Starting search for stock term: '{term}'")
        self.wait_for_spinner_to_disappear()
        filter_input = self._wait_for_stock_name_filter_input()
        filter_input.fill("")
        filter_input.fill(term)
        filter_input.press("Enter")
        self._debug("Search text entered; waiting for filtered stock rows")
        self.wait_for_spinner_to_disappear()
        try:
            self.page.wait_for_function(
                """(term) => {
                    const btn = Array.from(document.querySelectorAll("button[name='save_stock_details']"))
                      .find(b => b.offsetWidth > 0 && b.offsetHeight > 0);
                    if (!btn) return false;

                    const modalRoot = btn.closest(".modal-content") || btn.closest(".modal") || document;
                    const rows = Array.from(modalRoot.querySelectorAll("tbody[kendogridtablebody] tr"))
                      .filter(row => {
                        const style = window.getComputedStyle(row);
                        return style.display !== "none" && style.visibility !== "hidden" && row.offsetParent !== null;
                      });

                    const stockNames = rows
                      .map(row => {
                        const cell = row.querySelector("td[aria-colindex='1']");
                        return (cell?.innerText || cell?.textContent || "").replace(/\\s+/g, " ").trim().toLowerCase();
                      })
                      .filter(Boolean);

                    const noDataNode = Array.from(modalRoot.querySelectorAll(
                      ".k-grid-norecords, .k-no-data, .k-grid-nodata, .k-nodata"
                    )).find(node => {
                      const text = (node.innerText || node.textContent || "").trim().toLowerCase();
                      return !text || text.includes("no data") || text.includes("no records");
                    });

                    if (noDataNode) return true;
                    if (!stockNames.length) return false;
                    if (!term) return true;
                    const termNorm = term.replace(/\\s+/g, " ").trim().toLowerCase();
                    return stockNames.some(text => text.includes(termNorm));
                }""",
                arg=term,
                timeout=self._timeout_ms,
            )
        except PlaywrightTimeoutError as exc:
            logger.error("Timed out waiting for stock rows for '%s' — closing modal", term)
            self._cancel_stock_selection()
            raise Exception("The Entered stock doesn't match any row")


    def _select_matching_stock_row(self, term: str) -> None:
        if not self._click_matching_stock_row(term):
            self._cancel_stock_selection()
            raise InvalidStockSearchError(
                f"Invalid stock search term '{term}': no matching stock found in Stock Picker"
            )

    def _click_matching_stock_row(self, term: str) -> bool:
        self._debug(f"Selecting best matching stock row for: {term}")
        self.wait_for_spinner_to_disappear()
        try:
            selected_text = self.page.wait_for_function(
                """(term) => {
                    const btn = Array.from(document.querySelectorAll("button[name='save_stock_details']"))
                      .find(b => b.offsetWidth > 0 && b.offsetHeight > 0);
                    if (!btn) return false;

                    const modalRoot = btn.closest(".modal-content") || btn.closest(".modal") || document;
                    const noDataNode = Array.from(modalRoot.querySelectorAll(
                      ".k-grid-norecords, .k-no-data, .k-grid-nodata, .k-nodata"
                    )).find(node => {
                      const text = (node.innerText || node.textContent || "").trim().toLowerCase();
                      return !text || text.includes("no data") || text.includes("no records");
                    });
                    if (noDataNode) return "__NO_MATCH__";

                    const rows = Array.from(modalRoot.querySelectorAll("tbody[kendogridtablebody] tr"))
                      .filter(row => {
                        const style = window.getComputedStyle(row);
                        return style.display !== "none" && style.visibility !== "hidden" && row.offsetParent !== null;
                      });
                    if (!rows.length) return false;

                    const entries = rows.map(row => ({
                      node: row,
                      cell: row.querySelector("td[aria-colindex='1']"),
                      text: (row.querySelector("td[aria-colindex='1']")?.innerText
                        || row.querySelector("td[aria-colindex='1']")?.textContent || "")
                        .replace(/\\s+/g, " ").trim()
                    })).filter(entry => entry.text);

                    // When several rows match the same search term (e.g. a
                    // shared "Kelly Labels - DiversiPrint" prefix across
                    // several finish variants), PrintSmith marks exactly
                    // one of them as k-state-selected (confirmed live) —
                    // prefer that one within whichever priority tier
                    // matches, instead of just the first in DOM order.
                    const isPreselected = (row) =>
                      row.classList.contains('k-state-selected') ||
                      row.classList.contains('k-selected') ||
                      row.getAttribute('aria-selected') === 'true';
                    const pickBest = (list) => {
                      if (!list.length) return null;
                      return list.find(entry => isPreselected(entry.node)) || list[0];
                    };

                    const termNorm = term.replace(/\\s+/g, " ").trim().toLowerCase();
                    let target = pickBest(entries.filter(entry => entry.text.replace(/\\s+/g, " ").trim().toLowerCase() === termNorm));
                    if (!target) target = pickBest(entries.filter(entry => entry.text.replace(/\\s+/g, " ").trim().toLowerCase().startsWith(termNorm)));
                    if (!target) target = pickBest(entries.filter(entry => entry.text.replace(/\\s+/g, " ").trim().toLowerCase().includes(termNorm)));
                    if (!target) return "__NO_MATCH__";

                    const clickable = target.cell || target.node;
                    clickable.scrollIntoView({ block: "center" });
                    clickable.click();
                    return target.text;
                }""",
                arg=term,
                timeout=self._timeout_ms,
            ).json_value()
        except PlaywrightTimeoutError:
            selected_text = "__NO_MATCH__"

        if not selected_text or selected_text == "__NO_MATCH__":
            return False
        self._last_stock_row_text = selected_text
        self.wait_for_spinner_to_disappear()
        self._wait_for_stock_row_selected(selected_text)
        return True

    @staticmethod
    def _stock_filter_value(value: Any) -> str:
        if value is None or isinstance(value, bool):
            return ""
        if isinstance(value, (int, float)):
            # Keep every digit the backend sent: repr() is the shortest
            # text that round-trips the float, and Decimal formatting
            # writes it positionally (0.00001, not 1e-05).
            return format(Decimal(repr(value)), "f")
        return " ".join(str(value).split())

    def _mark_stock_filter_input(self, key: str, log_miss: bool = False) -> bool:
        """Tag the filter input under the column whose header matches one
        of the key's labels, so Playwright can target it. False when that
        column isn't shown in the Stock Picker; with log_miss, the visible
        column headers are logged to show what PSV actually calls them.
        """
        result = self.page.evaluate(
            """([key, labels]) => {
                const btn = Array.from(document.querySelectorAll("button[name='save_stock_details']"))
                  .find(b => b.offsetWidth > 0 && b.offsetHeight > 0);
                if (!btn) return ["<stock modal not visible>"];
                const modalRoot = btn.closest(".modal-content") || btn.closest(".modal") || document;
                modalRoot.querySelectorAll(`[data-bot-stock-filter="${key}"]`)
                  .forEach(node => node.removeAttribute("data-bot-stock-filter"));

                const headerText = th => (th.innerText || th.textContent || "")
                  .replace(/\\s+/g, " ").trim().toLowerCase();
                const headers = Array.from(modalRoot.querySelectorAll("th[role='columnheader']"))
                  .filter(th => th.offsetWidth > 0);
                const header = headers.find(th => {
                  const text = headerText(th);
                  return labels.some(label => text === label || text.startsWith(label + " "));
                });
                const colIndex = header?.getAttribute("aria-colindex");
                if (!colIndex) {
                  return headers.map(th => `${th.getAttribute("aria-colindex")}:${headerText(th)}`);
                }
                const input = modalRoot.querySelector(
                  `tr.k-filter-row td[aria-colindex="${colIndex}"] input`
                );
                if (!input) return [`${colIndex}:<no filter input>`];
                input.setAttribute("data-bot-stock-filter", key);
                return true;
            }""",
            [key, list(self.STOCK_ATTRIBUTE_COLUMNS[key])],
        )
        if result is True:
            return True
        if log_miss:
            self._debug(
                f"Stock Picker '{key}' column not found by labels "
                f"{self.STOCK_ATTRIBUTE_COLUMNS[key]}; visible headers: {result}"
            )
        return False

    def _show_stock_attribute_columns(self, stock_attributes: Any) -> None:
        """Turn on, via Customize Columns, every attribute column that has
        a value to filter by but isn't shown. PSV saves the choice for the
        user, so the columns are left on.
        """
        if not isinstance(stock_attributes, Mapping):
            return
        missing = [
            key
            for key in self.STOCK_ATTRIBUTE_COLUMN_OPTIONS
            if self._stock_filter_value(stock_attributes.get(key))
            and not self._mark_stock_filter_input(key)
        ]
        if not missing:
            return
        labels = [self.STOCK_ATTRIBUTE_COLUMN_OPTIONS[key] for key in missing]
        self._debug(f"Showing hidden Stock Picker columns via Customize Columns: {labels}")
        try:
            self._loc(self.STOCK_CUSTOMIZE_COLUMNS_BUTTON).first.click(timeout=self._timeout_ms)
            overlay = self._loc(self.STOCK_COLUMNS_OVERLAY).last
            overlay.wait_for(state="visible", timeout=self._timeout_ms)
            for label in labels:
                self._check_stock_column_option(overlay, label)
            overlay.get_by_role("button", name="Save", exact=True).click(timeout=self._timeout_ms)
            overlay.wait_for(state="hidden", timeout=self._timeout_ms)
        except Exception:
            logger.warning("Could not show Stock Picker columns %s", labels, exc_info=True)
            self._close_stock_columns_overlay()
            return
        self.wait_for_spinner_to_disappear()
        self._wait_for_stock_columns_shown(missing)

    def _check_stock_column_option(self, overlay: Any, label: str) -> None:
        # Anchored so "Color" doesn't also match "Generic Color".
        option = overlay.locator(".custom-dropdown-line-item").filter(
            has=self.page.locator(
                "label.ui-chkbox-label", has_text=re.compile(rf"^\s*{re.escape(label)}\s*$")
            )
        ).first
        box = option.locator(".ui-chkbox-box").first
        box.wait_for(state="visible", timeout=self._timeout_ms)
        if "ui-state-active" in (box.get_attribute("class") or ""):
            return
        box.click(timeout=self._timeout_ms)
        self._debug(f"Checked Customize Columns option '{label}'")

    def _close_stock_columns_overlay(self) -> None:
        overlay = self._loc(self.STOCK_COLUMNS_OVERLAY)
        if overlay.count() == 0:
            return
        try:
            overlay.last.get_by_role("button", name="Cancel", exact=True).click(
                timeout=self._timeout_ms
            )
        except Exception:
            self.page.keyboard.press("Escape")

    def _wait_for_stock_columns_shown(self, keys: list[str]) -> None:
        deadline_ms = self.STOCK_COLUMN_SHOWN_TIMEOUT_MS
        step_ms = 500
        pending = list(keys)
        while pending and deadline_ms > 0:
            pending = [key for key in pending if not self._mark_stock_filter_input(key)]
            if pending:
                self.page.wait_for_timeout(step_ms)
                deadline_ms -= step_ms
        for key in pending:
            self._mark_stock_filter_input(key, log_miss=True)
            logger.warning("Stock Picker '%s' column still hidden after Customize Columns", key)

    def _apply_stock_attribute_filters(self, stock_attributes: Any) -> bool:
        """Type each stock attribute into its Stock Picker column filter.
        Null values and columns PSV doesn't show are skipped; returns
        whether any filter was applied.
        """
        if not isinstance(stock_attributes, Mapping):
            return False
        applied = []
        for key in self.STOCK_ATTRIBUTE_COLUMNS:
            value = self._stock_filter_value(stock_attributes.get(key))
            if not value:
                continue
            try:
                if not self._mark_stock_filter_input(key, log_miss=True):
                    self._debug(f"Stock Picker has no '{key}' column; skipping its filter")
                    continue
                filter_input = self.page.locator(f"[data-bot-stock-filter='{key}']").first
                filter_input.click(timeout=self._timeout_ms)
                filter_input.fill(value)
                filter_input.press("Enter")
                self.wait_for_spinner_to_disappear()
                applied.append(f"{key}={value}")
            except Exception:
                logger.warning("Could not apply the '%s' stock filter; skipping it", key, exc_info=True)
        if not applied:
            return False
        self._debug(f"Applied stock attribute filters: {', '.join(applied)}")
        self.page.wait_for_timeout(self.STOCK_FILTER_SETTLE_MS)
        self.wait_for_spinner_to_disappear()
        return True

    def _clear_stock_attribute_filters(self) -> None:
        cleared = False
        for key in self.STOCK_ATTRIBUTE_COLUMNS:
            try:
                if not self._mark_stock_filter_input(key):
                    continue
                filter_input = self.page.locator(f"[data-bot-stock-filter='{key}']").first
                if not filter_input.input_value().strip():
                    continue
                self._debug(f"Clearing Stock Picker '{key}' filter")
                filter_input.locator(
                    "xpath=ancestor::td[1]//button[.//span[contains(@class,'k-i-filter-clear')]]"
                ).first.click(timeout=self._timeout_ms)
                self.wait_for_spinner_to_disappear()
                cleared = True
            except Exception:
                logger.warning("Could not clear the '%s' stock filter", key, exc_info=True)
        if cleared:
            self.page.wait_for_timeout(self.STOCK_FILTER_SETTLE_MS)
            self.wait_for_spinner_to_disappear()

    def _wait_for_stock_row_selected(self, selected_text: str) -> None:
        normalized_target = " ".join((selected_text or "").split()).strip().lower()
        self.page.wait_for_function(
            """(targetText) => {
                const btn = Array.from(document.querySelectorAll("button[name='save_stock_details']"))
                  .find(b => b.offsetWidth > 0 && b.offsetHeight > 0);
                if (!btn) return false;

                const modalRoot = btn.closest(".modal-content") || btn.closest(".modal") || document;
                const rows = Array.from(modalRoot.querySelectorAll("tbody[kendogridtablebody] tr"))
                  .filter(row => {
                    const style = window.getComputedStyle(row);
                    return style.display !== "none" && style.visibility !== "hidden" && row.offsetParent !== null;
                  });

                const selectedRow = rows.find(row => {
                  const cell = row.querySelector("td[aria-colindex='1']");
                  const text = (cell?.innerText || cell?.textContent || "").replace(/\\s+/g, " ").trim().toLowerCase();
                  const isSelected =
                    row.getAttribute("aria-selected") === "true" ||
                    row.classList.contains("k-selected") ||
                    row.classList.contains("k-state-selected") ||
                    row.classList.contains("highlightedRow") ||
                    row.querySelector("[aria-selected='true'], .k-selected, .k-state-selected");
                  return text === targetText && isSelected;
                });

                if (selectedRow) return true;
                return !btn.disabled && btn.getAttribute("disabled") === null;
            }""",
            arg=normalized_target,
            timeout=self._timeout_ms,
        )

    def _confirm_stock_selection(self) -> None:
        self._debug("Confirming stock selection")
        self.wait_for_spinner_to_disappear()
        confirm_loc = self._loc(self.STOCK_CONFIRM_BUTTON).first
        confirm_loc.wait_for(state="visible", timeout=self._timeout_ms)
        if not self._wait_for_stock_confirm_enabled(self.STOCK_CONFIRM_ENABLED_TIMEOUT_MS):
            # On some tenants the JS row click doesn't register as a Kendo
            # selection, so Confirm stays disabled; a real click does.
            logger.warning(
                "Stock Picker Confirm still disabled after row click; "
                "retrying with Playwright click on row '%s'",
                self._last_stock_row_text,
            )
            self._playwright_click_stock_row(self._last_stock_row_text)
        confirm_loc.click(timeout=self._timeout_ms)
        self.wait_for_spinner_to_disappear()

    def _wait_for_stock_confirm_enabled(self, timeout_ms: int) -> bool:
        try:
            self.page.wait_for_function(
                """() => {
                    const btn = Array.from(document.querySelectorAll("button[name='save_stock_details']"))
                      .find(b => b.offsetWidth > 0 && b.offsetHeight > 0);
                    return !!btn && !btn.disabled && btn.getAttribute("disabled") === null;
                }""",
                timeout=timeout_ms,
            )
            return True
        except PlaywrightTimeoutError:
            return False

    def _playwright_click_stock_row(self, row_text: str) -> None:
        """Click the Stock Picker row whose name matches row_text with a
        real Playwright click. Logs and returns if the row isn't found.
        """
        target = " ".join((row_text or "").split()).lower()
        if not target:
            logger.warning("No stock row text recorded; skipping Playwright row click")
            return
        found = self.page.evaluate(
            """(targetText) => {
                const btn = Array.from(document.querySelectorAll("button[name='save_stock_details']"))
                  .find(b => b.offsetWidth > 0 && b.offsetHeight > 0);
                if (!btn) return false;
                const modalRoot = btn.closest(".modal-content") || btn.closest(".modal") || document;
                modalRoot.querySelectorAll("[data-bot-stock-row]")
                  .forEach(node => node.removeAttribute("data-bot-stock-row"));
                const cell = Array.from(modalRoot.querySelectorAll(
                  "tbody[kendogridtablebody] tr td[aria-colindex='1']"
                )).find(td => td.offsetParent !== null &&
                  (td.innerText || td.textContent || "").replace(/\\s+/g, " ").trim().toLowerCase() === targetText);
                if (!cell) return false;
                cell.setAttribute("data-bot-stock-row", "target");
                return true;
            }""",
            target,
        )
        if not found:
            logger.warning("Stock row '%s' not found for Playwright click", row_text)
            return
        row_cell = self.page.locator("[data-bot-stock-row='target']").first
        row_cell.scroll_into_view_if_needed(timeout=self._timeout_ms)
        row_cell.click(timeout=self._timeout_ms)
        self.wait_for_spinner_to_disappear()
        if self._wait_for_stock_confirm_enabled(self.STOCK_CONFIRM_ENABLED_TIMEOUT_MS):
            self._debug("Stock Picker Confirm enabled after Playwright row click")
        else:
            logger.warning("Stock Picker Confirm still disabled after Playwright row click")

    def _cancel_stock_selection(self) -> None:
        self._debug("Cancelling stock picker because no matching stock was found")
        self.wait_for_spinner_to_disappear()
        cancel_loc = self._loc(self.STOCK_CANCEL_BUTTON).first
        cancel_loc.wait_for(state="visible", timeout=self._timeout_ms)
        cancel_loc.click(timeout=self._timeout_ms)
        self.wait_for_spinner_to_disappear()

    # ------------------------------------------------------------------
    # Charges modal internals
    # ------------------------------------------------------------------

    def _open_add_new_charges_modal(self) -> None:
        self._debug("Opening Add New Charges modal from Price Breakup")
        self.wait_for_spinner_to_disappear()
        visible_modals_before = self.page.evaluate(
            """() => Array.from(document.querySelectorAll("div.modal")).filter(m => {
                const style = window.getComputedStyle(m);
                return style.display !== "none" && style.visibility !== "hidden";
            }).length"""
        )
        self.click(self.ADD_JOB_CHARGE_BUTTON)
        self.page.wait_for_function(
            """(before) => Array.from(document.querySelectorAll("div.modal")).filter(m => {
                const style = window.getComputedStyle(m);
                return style.display !== "none" && style.visibility !== "hidden";
            }).length > before""",
            arg=visible_modals_before,
            timeout=self._timeout_ms,
        )
        self.wait_for_visible(self.CHARGES_MODAL)
        self.wait_for_spinner_to_disappear()
        self._loc(self.CHARGES_SEARCH_INPUT).first.wait_for(
            state="visible", timeout=self._timeout_ms
        )

    def _read_existing_charge_rows(self) -> list[tuple[str, str]]:
        """Return (row_id, name) for each charge listed in the Charges grid,
        in grid order. row_id is the row's "charge_index_N" id.

        Selecting a stock (or setting the quantity) can make PrintSmith
        auto-add stock/press level charges asynchronously. Wait briefly
        after the spinner clears to let those charges finish rendering
        before we read the list, otherwise the filter runs too early and
        misses them.
        """
        self.wait_for_spinner_to_disappear()
        # Give PSV a moment to finish rendering auto-added P/S charges.
        self.page.wait_for_timeout(1500)
        self.wait_for_spinner_to_disappear()
        rows = self.page.evaluate(
            """() => Array.from(document.querySelectorAll("div[id^='charge_index_']"))
                .filter(row => /^charge_index_\\d+$/.test(row.id) && row.offsetParent !== null)
                .map(row => {
                    const nameEl = row.querySelector('.charge_desc_label');
                    return [row.id, (nameEl?.textContent || '').trim()];
                })
                .filter(([, name]) => name)"""
        ) or []
        return [(str(row_id), str(name)) for row_id, name in rows]

    def _read_existing_charge_names(self) -> list[str]:
        """Return the names of charges already listed in the Charges grid."""
        return [name for _, name in self._read_existing_charge_rows()]

    def _filter_existing_charges(
        self, charges: list, existing_keys: set[str] | None = None
    ) -> list:
        if existing_keys is None:
            existing_keys = self._existing_charge_keys()

        remaining = []
        for charge in charges:
            # Amended charges go through _split_amended_charges instead.
            term = self._normalize_charge(charge)["charge_name"]
            if term and self._charge_match_key(term) in existing_keys:
                self._debug(f"Skipping charge already on the job: {term}")
                continue
            remaining.append(charge)
        return remaining

    def _existing_charge_keys(self) -> set[str]:
        existing_names = self._read_existing_charge_names()
        self._debug(f"Charges already on the job: {existing_names}")
        return {self._charge_match_key(name) for name in existing_names}

    def _add_new_job_charges(
        self,
        charges: list,
        *,
        copies_quantity: Any = None,
        amended_charges: list | None = None,
    ) -> None:
        """Add only charges not already on the job.

        An amended charge whose original_name is already on the job is
        amended in place (that grid row is edited) instead of being added
        a second time. The rest go through the Add New Charges modal.
        """
        existing_names = self._read_existing_charge_names()
        self._debug(f"Charges already on the job: {existing_names}")
        existing_keys = {self._charge_match_key(name) for name in existing_names}
        charges = self._filter_existing_charges(charges or [], existing_keys)
        to_amend, amended_charges = self._split_amended_charges(
            amended_charges or [], existing_names
        )
        for charge_data in to_amend:
            if not self._amend_existing_charge(charge_data):
                amended_charges.append(charge_data)
        if not charges and not amended_charges:
            self._debug("All provided charges already exist on the job; skipping charges modal")
            return

        self._open_add_new_charges_modal()
        self._add_job_charges(charges, copies_quantity=copies_quantity)
        self._add_amended_charges(amended_charges)
        self._debug("Saving selected charges")
        self.wait_for_spinner_to_disappear()
        self.click(self.CHARGES_SAVE_BUTTON)
        self.wait_for_spinner_to_disappear()

    def _add_job_charges(self, charges: list, *, copies_quantity: Any = None) -> None:
        if not charges:
            self._debug("No job charges provided")
            return

        copies_quantity_text = self._quantity_text(copies_quantity)

        for charge in charges:
            charge_data = self._normalize_charge(charge)
            term = charge_data["charge_name"]
            if not term:
                continue
            self._debug(f"Adding charge from search: {term}")
            selected = self._select_charge_from_search(term)
            if not selected:
                self._debug(f"Skipping unmatched or empty charge search result: {term}")
                continue
            quantity = charge_data.get("quantity")
            if self._is_laminate_copy_quantity_charge(term):
                if copies_quantity_text:
                    quantity = copies_quantity_text
                    self._debug(
                        f"Using Copies quantity '{copies_quantity_text}' for laminate charge '{term}'"
                    )
                else:
                    self._debug(
                        f"Charge '{term}' requires Copies quantity, but no Copies value was captured"
                    )
            if str(quantity or "").strip():
                quantity_filled = self._try_fill_optional_charge_quantity(quantity)
                if not quantity_filled:
                    self._debug(
                        f"Charge '{term}' does not expose a quantity field; ignoring provided quantity"
                    )
            else:
                self._debug(
                    f"No quantity provided for charge '{term}'; skipping quantity entry"
                )
            self._confirm_charge_item(term)

    def _add_amended_charges(self, charges: list) -> None:
        """Add amended charges inside the already-open charges modal.

        An amended charge is searched by its original_name (the catalog
        charge it was changed from). One with no original_name (a manual
        charge) uses the first "Always Ask" charge from PSV's charge
        definitions instead. Either way, after the charge is selected its
        quantity, price and description are overwritten, the description
        getting the amended charge_name.
        """
        if not charges:
            return

        for charge in charges:
            charge_data = self._normalize_amended_charge(charge)
            description = charge_data["charge_name"]
            if charge_data["original_name"]:
                candidates = [charge_data["original_name"]]
            else:
                candidates = self._ask_charge_names()[: self.MAX_ASK_CHARGE_CANDIDATES]
                self._debug(
                    f"Amended charge '{description}' has no original_name; "
                    f"using an 'Always Ask' charge"
                )

            term = next(
                (name for name in candidates if self._select_charge_from_search(name)),
                None,
            )
            if term is None:
                self._debug(
                    f"Skipping amended charge '{description}': no searchable charge "
                    f"found (tried {candidates})"
                )
                continue

            self._debug(
                f"Amended charge: searched '{term}', setting description='{description}' "
                f"quantity={charge_data['quantity']!r} price={charge_data['price']!r}"
            )
            self._try_fill_optional_charge_quantity(charge_data["quantity"])
            if not self._fill_charge_input("input[name='price']", charge_data["price"]):
                self._debug(f"Charge '{term}' does not expose a price field")
            if not self._fill_charge_input("input[name='chargeDesc']", description):
                self._debug(f"Charge '{term}' does not expose a description field")
            self._confirm_charge_item(term)

    def _normalize_amended_charge(self, charge: Any) -> dict[str, Any]:
        charge_data = self._normalize_charge(charge)
        original_name = ""
        if isinstance(charge, Mapping):
            original_name = str(charge.get("original_name") or "").strip()
        charge_data["original_name"] = original_name
        if not charge_data["charge_name"]:
            charge_data["charge_name"] = original_name
        return charge_data

    def _split_amended_charges(
        self, charges: list, existing_names: list[str]
    ) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
        """Split amended charges into (to_amend, to_add), both normalized.

        - original_name on the job -> amend that row in place. Each grid
          row is claimed by one amended charge at most, so two amended
          charges from the same original need two such rows on the job.
        - new name (charge_name) already on the job -> skipped; it was
          amended or added on an earlier run.
        - anything else -> added through the Add New Charges modal.
        """
        available = Counter(self._charge_match_key(name) for name in existing_names)
        to_amend: list[dict[str, Any]] = []
        to_add: list[dict[str, Any]] = []
        for charge in charges:
            charge_data = self._normalize_amended_charge(charge)
            description = charge_data["charge_name"]
            new_key = self._charge_match_key(description)
            original_key = self._charge_match_key(charge_data["original_name"])
            renamed = bool(original_key) and new_key != original_key

            if renamed and new_key in available:
                self._debug(f"Skipping charge already on the job: {description}")
                continue
            if original_key and available[original_key] > 0:
                available[original_key] -= 1
                self._debug(
                    f"Amended charge '{description}': original "
                    f"'{charge_data['original_name']}' is already on the job; amending it"
                )
                to_amend.append(charge_data)
                continue
            if new_key and new_key in available:
                self._debug(f"Skipping charge already on the job: {description}")
                continue
            to_add.append(charge_data)
        return to_amend, to_add

    def _amend_existing_charge(self, charge_data: Mapping[str, Any]) -> bool:
        """Edit the first grid row named charge_data["original_name"]: set its
        quantity, price and description (the amended charge_name), then
        Confirm and Done. Returns False when no such row is on the job, so
        the caller can add the charge instead.

        Clicking a row's description opens the same #charges_popup modal as
        Add New, with that charge expanded: chargeDesc / preset_quantity /
        price inputs plus a Confirm button (name='update') that stays
        disabled until a value changes.
        """
        original_key = self._charge_match_key(charge_data["original_name"])
        description = charge_data["charge_name"]
        # Re-read every time: a Done re-renders the grid, and an amended
        # row no longer carries its original name, so the next lookup for
        # the same original lands on the next unamended row.
        row_id = next(
            (
                row_id
                for row_id, name in self._read_existing_charge_rows()
                if self._charge_match_key(name) == original_key
            ),
            None,
        )
        if row_id is None:
            self._debug(
                f"Amended charge '{description}': original "
                f"'{charge_data['original_name']}' no longer on the job; adding it instead"
            )
            return False

        self._debug(
            f"Amending existing charge row {row_id} ('{charge_data['original_name']}'): "
            f"description='{description}' quantity={charge_data['quantity']!r} "
            f"price={charge_data['price']!r}"
        )
        link = self.page.locator(f"div#{row_id}:visible a.charge-desc").first
        link.scroll_into_view_if_needed(timeout=self._timeout_ms)
        link.click(timeout=self._timeout_ms)
        modal = self._visible_charges_modal()
        self.wait_for_spinner_to_disappear()

        self._fill_visible_charge_input("input[name='preset_quantity']", charge_data["quantity"])
        if not self._fill_visible_charge_input("input[name='price']", charge_data["price"]):
            self._debug(f"Charge row {row_id} does not expose a price field")
        if not self._fill_visible_charge_input("input[name='chargeDesc']", description):
            self._debug(f"Charge row {row_id} does not expose a description field")

        confirm_loc = modal.locator("input[name='update'][value='Confirm']:visible").first
        try:
            confirm_loc.wait_for(state="visible", timeout=self._timeout_ms)
            self.page.wait_for_function(
                """() => Array.from(document.querySelectorAll(
                        "div#charges_popup input[name='update'][value='Confirm']"))
                    .some(btn => btn.offsetParent !== null && !btn.disabled)""",
                timeout=self._timeout_ms,
            )
            confirm_loc.click(timeout=self._timeout_ms)
            self.wait_for_spinner_to_disappear()
        except PlaywrightTimeoutError:
            # Confirm only enables once a value differs from what PSV holds,
            # so a charge that already matches has nothing to confirm.
            self._debug(
                f"Confirm stayed disabled for charge row {row_id}; "
                "values already match, nothing to update"
            )

        self._debug("Saving amended charge")
        self.click(self.CHARGES_SAVE_BUTTON)
        self.wait_for_spinner_to_disappear()
        self.page.locator("div#charges_popup:visible").first.wait_for(
            state="hidden", timeout=self._timeout_ms
        )
        return True

    def _fill_visible_charge_input(self, selector: str, value: Any) -> bool:
        """Like _fill_charge_input, but only targets the field that is
        actually shown. An opened grid row's modal also renders the
        collapsed forms of the job's other charges, so the first match in
        the DOM may belong to a different charge.
        """
        text = str(value if value is not None else "").strip()
        if not text:
            return False

        modal = self._visible_charges_modal()
        locator = modal.locator(f"{selector}:visible").first
        if locator.count() == 0:
            return False
        locator.click(timeout=self._timeout_ms)
        locator.fill("")
        locator.fill(text)
        locator.press("Tab")
        locator.evaluate(
            """(el, newValue) => {
                el.value = newValue;
                el.dispatchEvent(new Event("input", { bubbles: true }));
                el.dispatchEvent(new Event("change", { bubbles: true }));
                el.dispatchEvent(new Event("blur", { bubbles: true }));
            }""",
            text,
        )
        self.wait_for_spinner_to_disappear()
        return True

    def _ask_charge_names(self) -> list[str]:
        """Names of the "Always Ask" charges PSV offers in the charges modal,
        in the order PSV lists them. Same endpoint the modal itself calls
        when it opens; fetched once per page object.
        """
        cached = getattr(self, "_ask_charge_names_cache", None)
        if cached is not None:
            return cached

        try:
            tree = PsvApi(self.page).get(self.CHARGE_DEFINITIONS_PATH)
        except Exception as exc:
            self._debug(f"Could not load charge definitions: {exc}")
            return []

        names: list[str] = []
        pending = list(reversed(tree if isinstance(tree, list) else []))
        while pending:
            node = pending.pop()
            if not isinstance(node, Mapping):
                continue
            if node.get("type") == "Charge" and node.get("method") == "Ask":
                name = " ".join(str(node.get("data") or node.get("label") or "").split())
                # "<untitled>" can't be told apart from other untitled
                # charges in the search box, so it is never used.
                if name and name.lower() != "<untitled>" and name not in names:
                    names.append(name)
            pending.extend(reversed(node.get("children") or []))

        self._debug(f"Found {len(names)} 'Always Ask' charge(s); first: {names[:3]}")
        self._ask_charge_names_cache = names
        return names

    def _select_charge_from_search(self, term: str) -> bool:
        self._debug(f"Charge search: term={term}")
        self.wait_for_spinner_to_disappear()
        search_input = self._get_ready_charges_search_input()
        self._debug("Charge search: input focused")
        search_input.fill("")
        search_input.fill(term)
        self._debug("Charge search: sending input term")

        try:
            target_index = self.page.wait_for_function(
                """(term) => {
                    const normalize = str => (str || "")
                        .normalize("NFKD")
                        .replace(/[\\u0300-\\u036f]/g, "")
                        .replace(/\\s+/g, " ")
                        .trim()
                        .toLowerCase();
                    const normalizedTerm = normalize(term);
                    if (!normalizedTerm) return -2;

                    const noDataNode = Array.from(document.querySelectorAll(
                      ".k-animation-container .k-nodata, .k-list .k-nodata, .k-no-data, .k-list-nodata"
                    )).find(node => {
                      const text = (node.innerText || node.textContent || "").trim().toLowerCase();
                      return !text || text.includes("no data") || text.includes("no records");
                    });
                    if (noDataNode) return -2;

                    const allItems = Array.from(document.querySelectorAll(
                      ".k-animation-container .k-item, .k-list .k-item, li.k-item, .k-list-item"
                    ));
                    const visibleItems = allItems.filter(item => {
                        const style = window.getComputedStyle(item);
                        return style.display !== "none" && style.visibility !== "hidden" && item.offsetParent !== null;
                    });

                    if (!visibleItems.length) return false;

                    const entries = visibleItems.map((node, idx) => ({
                      idx,
                      text: normalize(node.innerText || node.textContent || "")
                    }));

                    const match = entries.find(e => e.text === normalizedTerm)
                               ?? entries.find(e => e.text.startsWith(normalizedTerm))
                               ?? entries.find(e => e.text.includes(normalizedTerm))
                               ?? null;

                    if (!match) return -2;
                    visibleItems[match.idx].scrollIntoView({ block: "nearest" });
                    return match.idx;
                }""",
                arg=term,
                timeout=self._timeout_ms,
            ).json_value()
        except PlaywrightTimeoutError:
            target_index = -2

        self._debug(f"Charge search: target_index={target_index}")
        if target_index == -2:
            self._debug(f"Charge search found no matching item; skipping charge: {term}")
            return False

        item_locator = self.page.locator(
            ".k-animation-container .k-item, .k-list .k-item, li.k-item, .k-list-item"
        ).filter(has=self.page.locator("visible=true")).nth(target_index)
        item_locator.click(timeout=self._timeout_ms)

        self.wait_for_spinner_to_disappear()
        return True

    def _fill_charge_fields(
        self,
        *,
        quantity: Any = None,
        price: Any = None,
        description: str | None = None,
        notes: str | None = None,
    ) -> None:
        self.wait_for_spinner_to_disappear()
        self._fill_charge_input("input[name='preset_quantity']", quantity)
        self._fill_charge_input("input[name='price']", price)
        self._fill_charge_input("input[name='chargeDesc']", description)
        self._fill_charge_input("input[name='chargeNotes']", notes)

    def _visible_charges_modal(self):
        modal = self.page.locator("div#charges_popup:visible").last
        modal.wait_for(state="visible", timeout=self._timeout_ms)
        return modal

    def _charge_field_is_visible(self, selector: str) -> bool:
        modal = self._visible_charges_modal()
        return bool(
            modal.evaluate(
                """(node, cssSelector) => {
                    const field = node.querySelector(cssSelector);
                    if (!field) return false;
                    const style = window.getComputedStyle(field);
                    return (
                        style.display !== "none" &&
                        style.visibility !== "hidden" &&
                        field.offsetParent !== null
                    );
                }""",
                selector,
            )
        )

    def _try_fill_optional_charge_quantity(self, value: Any) -> bool:
        text = str(value or "").strip()
        if not text:
            return False

        try:
            modal = self._visible_charges_modal()
            field_exists = bool(
                modal.evaluate(
                    """(node) => {
                        const field = node.querySelector("input[name='preset_quantity']");
                        if (!field) return false;
                        const style = window.getComputedStyle(field);
                        return (
                            style.display !== "none" &&
                            style.visibility !== "hidden" &&
                            field.offsetParent !== null
                        );
                    }"""
                )
            )
            if not field_exists:
                return False

            locator = modal.locator("input[name='preset_quantity']").first
            locator.click(timeout=1500)
            locator.fill("", timeout=1500)
            locator.fill(text, timeout=1500)
            locator.press("Tab", timeout=1500)
            self.wait_for_spinner_to_disappear()
            return True
        except Exception:
            return False

    def _fill_charge_input(self, selector: str, value: Any) -> bool:
        if value is None:
            return False
        text = str(value).strip()
        if not text:
            return False

        modal = self._visible_charges_modal()
        if not self._charge_field_is_visible(selector):
            return False
        locator = modal.locator(selector).first
        locator.wait_for(state="visible", timeout=self._timeout_ms)
        locator.click()
        locator.fill("")
        locator.fill(text)
        locator.press("Tab")
        locator.evaluate(
            """(el, newValue) => {
                el.value = newValue;
                el.dispatchEvent(new Event("input", { bubbles: true }));
                el.dispatchEvent(new Event("change", { bubbles: true }));
                el.dispatchEvent(new Event("blur", { bubbles: true }));
            }""",
            text,
        )
        self.wait_for_spinner_to_disappear()
        return True

    def _normalize_charge(self, charge: Any) -> dict[str, Any]:
        if isinstance(charge, Mapping):
            return {
                "charge_name": str(
                    charge.get("charge_name")
                    or charge.get("name")
                    or charge.get("charge")
                    or ""
                ).strip(),
                "quantity": charge.get("quantity"),
                "price": self._first_value(
                    charge,
                    ("price", "charge_price", "amount"),
                ),
                "description": str(charge.get("description") or "").strip(),
            }
        return {
            "charge_name": str(charge or "").strip(),
            "quantity": None,
            "price": None,
            "description": "",
        }

    def _is_laminate_copy_quantity_charge(self, charge_name: str) -> bool:
        charge_key = self._charge_match_key(charge_name)
        return any(
            self._charge_match_key(laminate_charge) in charge_key
            for laminate_charge in self.LAMINATE_COPY_QUANTITY_CHARGES
        )

    def _charge_match_key(self, value: Any) -> str:
        return "".join(str(value or "").replace("×", "x").lower().split())

    def _quantity_text(self, value: Any) -> str:
        if value is None:
            return ""
        return str(value).strip()

    def _normalize_other_charge(self, charge: Any) -> dict[str, Any]:
        if isinstance(charge, Mapping):
            charge_name = self._first_present_value(
                charge,
                ("charge_name", "name", "charge"),
            )
            price = self._first_present_value(
                charge,
                ("charge_price", "price", "amount"),
            )
            quantity = self._first_present_value(charge, ("quantity", "qty"))
            return {
                "charge_name": str(charge_name).strip(),
                "quantity": quantity,
                "price": price,
            }
        return {
            "charge_name": str(charge or "").strip(),
            "quantity": "",
            "price": "",
        }

    def _first_present_value(self, data: Mapping[str, Any], keys: tuple[str, ...]) -> Any:
        for key in keys:
            value = data.get(key)
            if value is not None and str(value).strip():
                return value
        return ""

    def _first_value(self, data: Mapping[str, Any], keys: tuple[str, ...]) -> Any:
        for key in keys:
            value = data.get(key)
            if value is None:
                continue
            if str(value).strip():
                return value
        return None

    def _fill_charges_only_field(self, selector: str, value: Any, label: str) -> bool:
        text = str(value or "").strip()
        if not text:
            self._debug(f"Charges Only {label} is empty; skipping")
            return False

        self.wait_for_spinner_to_disappear()
        locator = self._loc(selector).first
        locator.wait_for(state="visible", timeout=self._timeout_ms)
        locator.click()
        locator.fill("")
        locator.fill(text)
        locator.press("Enter")
        self.wait_for_spinner_to_disappear()
        return True


    def _confirm_charge_item(self, term: str) -> None:
        self._debug(f"Confirming selected charge item: {term}")
        self.wait_for_spinner_to_disappear()
        modal = self._visible_charges_modal()
        confirm_loc = modal.locator("input[name='save_'][value='Add Charge']:visible").last
        confirm_loc.wait_for(state="visible", timeout=self._timeout_ms)
        self.page.wait_for_function(
            """() => {
                const modals = Array.from(document.querySelectorAll("div#charges_popup")).filter(node => {
                    const style = window.getComputedStyle(node);
                    return style.display !== "none" && style.visibility !== "hidden" && node.offsetParent !== null;
                });
                if (!modals.length) return false;
                const modal = modals[modals.length - 1];
                const buttons = Array.from(
                    modal.querySelectorAll("input[name='save_'][value='Add Charge']")
                ).filter(node => {
                    const style = window.getComputedStyle(node);
                    return style.display !== "none" && style.visibility !== "hidden";
                });
                if (!buttons.length) return false;
                return !buttons[buttons.length - 1].disabled;
            }""",
            timeout=self._timeout_ms,
        )
        confirm_loc.click(timeout=self._timeout_ms)
        self.wait_for_spinner_to_appear()
        self.wait_for_spinner_to_disappear()

    def _get_ready_charges_search_input(self):
        modal = self._visible_charges_modal()
        self.wait_for_spinner_to_disappear()
        search_loc = modal.locator(
            "kendo-combobox[name='search_combo'] input.k-input:visible"
        ).first
        search_loc.wait_for(state="visible", timeout=self._timeout_ms)
        search_loc.click()
        return search_loc

    def _wait_for_stock_confirm_button_visible(self) -> None:
        self.page.wait_for_function(
            """() => {
                const btn = Array.from(document.querySelectorAll("button[name='save_stock_details']"))
                  .find(b => b.offsetWidth > 0 && b.offsetHeight > 0);
                return !!btn;
            }""",
            timeout=self._timeout_ms,
        )

    def _wait_for_stock_name_filter_input(self):
        locator = self.page.wait_for_function(
            """() => {
                const btn = Array.from(document.querySelectorAll("button[name='save_stock_details']"))
                  .find(b => b.offsetWidth > 0 && b.offsetHeight > 0);
                if (!btn) return null;
                const modalRoot = btn.closest(".modal-content") || btn.closest(".modal") || document;

                const headers = Array.from(modalRoot.querySelectorAll("th[role='columnheader']"));
                const stockHeader = headers.find(th =>
                  (th.innerText || th.textContent || "").replace(/\\s+/g, " ").trim().toLowerCase().includes("stock name")
                );

                if (stockHeader) {
                  const colIndex = stockHeader.getAttribute("aria-colindex");
                  if (colIndex) {
                    const byAria = modalRoot.querySelector(
                      `tr.k-filter-row td[aria-colindex="${colIndex}"] input[kendofilterinput]`
                    );
                    if (byAria) return byAria;
                  }
                  const headerRow = stockHeader.closest("tr");
                  const headerCells = headerRow ? Array.from(headerRow.children) : [];
                  const idx = headerCells.indexOf(stockHeader);
                  if (idx >= 0) {
                    const filterRow = modalRoot.querySelector("tr.k-filter-row");
                    const filterCells = filterRow ? Array.from(filterRow.children) : [];
                    const byIdx = filterCells[idx]?.querySelector("input[kendofilterinput]");
                    if (byIdx) return byIdx;
                  }
                }
                return modalRoot.querySelector("tr.k-filter-row input[kendofilterinput]");
            }""",
            timeout=self._timeout_ms,
        )
        # Return a Playwright ElementHandle-backed locator
        element = locator.as_element()
        if element is None:
            raise PlaywrightTimeoutError("Could not find Stock Name filter input in stock modal")
        return self.page.locator("tr.k-filter-row input[kendofilterinput]").first
