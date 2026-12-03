import logging

from playwright.sync_api import TimeoutError as PlaywrightTimeoutError

from app.v1.modules.bot.base_page import BasePage

logger = logging.getLogger(__name__)


class PricingMenuPage(BasePage):
    PRICING_MENU = "#pricing > a"
    # Option <li> ids are duplicated in PSV, so options are matched by text.
    MENU_OPTION = (
        "xpath=//li[@id='pricing']"
        "//ul[contains(@class,'dot-dropdown-options-items')]"
        "//a[normalize-space()='{}']"
    )
    STOCK_DEFINITION = "Stock Definition"
    # Grid toolbar (top right) funnel button.
    CLEAR_FILTERS_BUTTON = "button[name='reset_estimate_history_grid']"
    CLEAR_FILTERS_TIMEOUT_MS = 5000

    def open_stock_definition(self) -> None:
        self._open_option(self.STOCK_DEFINITION)

    def clear_grid_filters(self) -> bool:
        """Click "Clear All Filters" and wait for the grid to settle."""
        # The toolbar renders after the grid loads, so give it a moment.
        try:
            self._loc(self.CLEAR_FILTERS_BUTTON).first.wait_for(
                state="visible", timeout=self.CLEAR_FILTERS_TIMEOUT_MS
            )
        except PlaywrightTimeoutError:
            logger.warning("Clear All Filters button not found, skipping")
            return False

        logger.info("Clicking Clear All Filters")
        self.click(self.CLEAR_FILTERS_BUTTON)
        self.wait_for_spinner_to_disappear()
        return True

    def _open_option(self, option_text: str) -> None:
        logger.info("Opening Pricing > %s", option_text)
        self.click(self.PRICING_MENU)
        self.click(self.MENU_OPTION.format(option_text))
        self.wait_for_spinner_to_disappear()
        logger.info("Pricing > %s opened. URL: %s", option_text, self.page.url)
