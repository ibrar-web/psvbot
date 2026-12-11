import logging
from collections.abc import Mapping
from typing import Any

from playwright.sync_api import TimeoutError as PlaywrightTimeoutError

from app.v1.modules.bot.base_page import BasePage
from app.v1.modules.bot.config import DEBUG

logger = logging.getLogger(__name__)


class NewEstimatePage(BasePage):
    INVOICE_PAGE_URL_PART = "#/invoicing/invoice-page"
    CHOOSE_CUSTOMER_LABEL = (
        "xpath=//label[@name='choose_type' and normalize-space()='Choose Customer']"
    )
    CHOOSE_CUSTOMER_INPUT = (
        "xpath=//kendo-combobox[@name='choose_type_value']//input"
        " | //label[@name='choose_type']/following::kendo-combobox[1]//input"
    )
    NEXT_STEP_BUTTON = "xpath=//button[@name='next_step_button']"

    def _debug(self, message: str) -> None:
        if DEBUG:
            print(f"[PrintSmith][NewEstimatePage] {message}")
            logger.info(message)

    def complete_walk_in_job_method(
        self,
        data: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        self._wait_for_modal_ready()
        payload = data or {}
        requirements = payload.get("requirements") or []
        first_requirement = requirements[0] if isinstance(requirements, list) and requirements else {}
        if not isinstance(first_requirement, Mapping):
            first_requirement = {}
        selection_status = self._select_walk_in_customer(payload)
        self._select_job_method(
            str(
                payload.get("job_method")
                or first_requirement.get("job_method")
                or "Digital Color"
            )
        )
        self._wait_for_invoice_page()
        return selection_status

    def complete_existing_customer_job_method(
        self,
        job_method: str | None = None,
    ) -> dict[str, Any]:
        self._debug("Continuing new estimate with existing selected customer")
        self.wait_for_spinner_to_disappear()
        self._select_job_method(str(job_method or "Digital Color"))
        self._wait_for_invoice_page()
        return {
            "used_fallback_customer": False,
            "requested_customer_name": None,
            "selected_customer_name": None,
            "fallback_reason": None,
        }

    def complete_walk_in_digital_color(
        self,
        data: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        return self.complete_walk_in_job_method(data)

    def _wait_for_modal_ready(self) -> None:
        self._debug("Waiting for Choose Customer form on invoice page")
        self.wait_for_spinner_to_disappear()
        self.wait_for_visible(self.CHOOSE_CUSTOMER_LABEL)
        self.wait_for_visible(self.CHOOSE_CUSTOMER_INPUT)

    def _wait_for_customer_search_to_settle(self) -> None:
        self.wait_for_kendo_combobox_search_to_settle(
            "//kendo-combobox[@name='choose_type_value']//input"
            " | //label[@name='choose_type']/following::kendo-combobox[1]//input"
        )

    def _select_walk_in_customer(self, data: Mapping[str, str]) -> dict[str, Any]:
        """Try company name, then contact person, then fall back to walk-in."""
        fallback_customer_name = "walk-in"
        candidates: list[str] = []
        for key in ("company_name", "contact_person"):
            name = str(data.get(key) or "").strip()
            if name and name.lower() not in (c.lower() for c in candidates):
                candidates.append(name)

        self._wait_for_customer_search_to_settle()
        selection_outcome = "no_candidates"
        for customer_name in candidates:
            self._debug(f"Typing customer search: {customer_name}")
            self._replace_customer_search_value(customer_name)
            self._wait_for_customer_search_to_settle()

            self._debug(f"Selecting '{customer_name}' from customer dropdown")
            selection_outcome = self._select_customer_dropdown_option(customer_name)
            if selection_outcome == "selected":
                self._wait_for_customer_search_to_settle()
                return {
                    "used_fallback_customer": False,
                    "requested_customer_name": customer_name,
                    "selected_customer_name": customer_name,
                    "fallback_reason": None,
                }
            self._debug(f"Could not find '{customer_name}' in dropdown ({selection_outcome})")

        self._debug(f"No customer match; using fallback customer value: {fallback_customer_name}")
        self._replace_customer_search_value(fallback_customer_name)
        self._wait_for_customer_search_to_settle()
        self._debug("Selecting 'walk-in' from customer dropdown")
        self._select_walk_in_dropdown_option()
        self._wait_for_customer_search_to_settle()
        return {
            "used_fallback_customer": True,
            "requested_customer_name": " / ".join(candidates) or fallback_customer_name,
            "selected_customer_name": fallback_customer_name,
            "fallback_reason": selection_outcome,
        }

    def _replace_customer_search_value(self, value: str) -> None:
        locator = self._loc(self.CHOOSE_CUSTOMER_INPUT).first
        locator.wait_for(state="visible", timeout=self._timeout_ms)
        locator.click()
        locator.fill(value, timeout=self._timeout_ms)
        # Give the dropdown a moment to open and populate after typing
        self.page.wait_for_timeout(3500)
        # Trigger Angular/Kendo change detection if fill alone is not enough
        current = locator.input_value()
        if (current or "").strip() != (value or "").strip():
            self.page.evaluate(
                """([selector, newValue]) => {
                    const input = document.evaluate(
                      selector, document, null,
                      XPathResult.FIRST_ORDERED_NODE_TYPE, null
                    ).singleNodeValue;
                    if (!input) return;
                    input.value = newValue;
                    input.dispatchEvent(new Event('input', { bubbles: true }));
                    input.dispatchEvent(new Event('change', { bubbles: true }));
                    input.dispatchEvent(new KeyboardEvent('keyup', { bubbles: true, key: 'n' }));
                }""",
                [
                    "//kendo-combobox[@name='choose_type_value']//input"
                    " | //label[@name='choose_type']/following::kendo-combobox[1]//input",
                    value or "",
                ],
            )
            self.page.wait_for_timeout(3500)

    def _select_customer_dropdown_option(self, search_text: str) -> str:
        try:
            return self.page.wait_for_function(
                """(normalizedSearch) => {
                    const nodes = Array.from(document.querySelectorAll(
                      ".k-animation-container .k-item, .k-list .k-item, li.k-item, .k-list-item"
                    ));
                    const noDataNode = Array.from(document.querySelectorAll(
                      ".k-animation-container .k-nodata, .k-list .k-nodata, .k-no-data, .k-list-nodata"
                    )).find(node => {
                      const text = (node.innerText || node.textContent || "").trim().toLowerCase();
                      return text.includes("no data found");
                    });
                    if (noDataNode) return "no_data_found";
                    if (nodes.length === 0) return false;
                    const target = nodes.find(node => {
                      const text = (node.innerText || node.textContent || "").trim().toLowerCase();
                      return normalizedSearch && text === normalizedSearch;
                    });
                    if (target) {
                      target.scrollIntoView({ block: "center" });
                      target.click();
                      return "selected";
                    }
                    return "no_exact_match";
                }""",
                arg=search_text.strip().lower(),
                timeout=self._timeout_ms,
            ).json_value()
        except PlaywrightTimeoutError:
            return "timeout"

    def _select_walk_in_dropdown_option(self) -> None:
        self.page.wait_for_function(
            """() => {
                const nodes = Array.from(document.querySelectorAll(
                  ".k-animation-container .k-item, .k-list .k-item, li.k-item, .k-list-item"
                ));
                const normalize = (t) => (t || "").trim().toLowerCase();
                // Confirmed live: an account's customer list can have SEVERAL
                // "walk-in"-ish entries (e.g. "Walk-in . - CASH SALES", "No
                // Name Walk-in - CASH SALES") alongside the actual generic
                // one PrintSmith itself marks with a bracketed style
                // ("<<< WALK-IN >>>", no other text). A loose substring
                // match grabs whichever comes first in the list, which is
                // rarely the right one. Prefer, in order: a plain exact
                // "walk-in" match, then the bracketed form with nothing
                // else around it, then fall back to the old loose substring
                // match for accounts that have no clean entry at all.
                const isBracketWalkIn = (t) => /^<{2,3}\\s*walk[\\s-]?in\\s*>{2,3}$/i.test((t || "").trim());
                const getText = (node) => node.innerText || node.textContent || "";

                let target = nodes.find(node => normalize(getText(node)) === "walk-in");
                if (!target) target = nodes.find(node => isBracketWalkIn(getText(node)));
                if (!target) {
                  target = nodes.find(node => {
                    const text = normalize(getText(node));
                    return text.includes("walk-in") || text.includes("walk in");
                  });
                }
                if (!target) return false;
                target.scrollIntoView({ block: "center" });
                target.click();
                return true;
            }""",
            timeout=self._timeout_ms,
        )

    def _select_job_method(self, job_method: str) -> None:
        normalized_job_method = " ".join((job_method or "").split()).strip()
        if not normalized_job_method:
            normalized_job_method = "Digital Color"

        self._debug(f"Selecting job method: {normalized_job_method}")
        selected = self._click_job_method_button(normalized_job_method)
        # Tenants with many job methods show them a page at a time, and only
        # the current page's buttons are in the DOM: page forward with the
        # right arrow, then back with the left one, until the button shows.
        for direction in ("next", "back"):
            while not selected and self._turn_job_method_page(direction):
                selected = self._click_job_method_button(normalized_job_method)
        if not selected:
            raise ValueError(f"Unable to find job method button: {normalized_job_method}")
        self.wait_for_spinner_to_disappear()

        # Click Next only if the button is present and enabled
        next_loc = self._loc(self.NEXT_STEP_BUTTON)
        if next_loc.count() > 0 and next_loc.first.is_enabled():
            self._debug("Next button is enabled; clicking Next")
            next_loc.first.click()
            self.wait_for_spinner_to_disappear()

    def _turn_job_method_page(self, direction: str) -> bool:
        """Click the job method picker's next/back arrow and wait for its
        buttons to change. False when that arrow is hidden (no more pages).
        """
        turned = self.page.evaluate(
            """(direction) => {
                const group = document.querySelector("kendo-buttongroup[name='job_method_value']");
                const row = group && group.closest(".job_method");
                const arrow = row && row.querySelector(
                    direction === "next" ? "a.dot-next-arrow-icon" : "a.dot-back-arrow-icon"
                );
                if (!arrow || arrow.hidden || arrow.getClientRects().length === 0) return null;
                const titles = Array.from(group.querySelectorAll("button"))
                    .map(b => b.getAttribute("title")).join("|");
                arrow.click();
                return titles;
            }""",
            direction,
        )
        if turned is None:
            return False
        self._debug(f"Job method not on this page; turning job method page ({direction})")
        try:
            self.page.wait_for_function(
                """(before) => {
                    const titles = Array.from(document.querySelectorAll(
                        "kendo-buttongroup[name='job_method_value'] button"
                    )).map(b => b.getAttribute("title")).join("|");
                    return titles !== before;
                }""",
                arg=turned,
                timeout=5000,
            )
        except PlaywrightTimeoutError:
            self._debug("Job method page did not change after clicking the arrow")
            return False
        return True

    def _click_job_method_button(self, normalized_job_method: str) -> bool:
        return bool(self.page.evaluate(
            """(jobMethod) => {
                const normalize = value => (value || "")
                    .replace(/\\s+/g, " ")
                    .trim()
                    .toLowerCase();
                const target = normalize(jobMethod);
                const buttons = Array.from(
                    document.querySelectorAll("kendo-buttongroup[name='job_method_value'] button")
                );
                const button = buttons.find(node => {
                    const title = normalize(node.getAttribute("title"));
                    const label = normalize(
                        node.querySelector("label")?.innerText || node.innerText || node.textContent || ""
                    );
                    return title === target || label === target;
                });
                if (!button) return false;
                button.scrollIntoView({ block: "center" });
                button.click();
                return true;
            }""",
            normalized_job_method,
        ))

    def _wait_for_invoice_page(self) -> None:
        self._debug("Waiting for invoice page navigation")
        if self.INVOICE_PAGE_URL_PART in self.page.url:
            self._debug("Already on invoice page, skipping wait")
            return
        # Use wait_for_function instead of wait_for_url because Angular uses
        # hash-based routing (#/...) which does not trigger a real navigation
        # event — wait_for_url hangs indefinitely in headless/container mode.
        self.page.wait_for_function(
            """(urlPart) => window.location.href.includes(urlPart)""",
            arg=self.INVOICE_PAGE_URL_PART,
            timeout=self._timeout_ms,
        )
        self._debug(f"Invoice page URL confirmed: {self.page.url}")

    def _is_invoice_page(self) -> bool:
        return self.INVOICE_PAGE_URL_PART in (self.page.url or "")
