import logging
from typing import Any, Dict

from playwright.sync_api import Page

from app.v1.modules.bot.pricing_fetch.flow_runner import (
    FetchResult,
    run_pricing_flow,
)
from app.v1.modules.bot.pricing_fetch.psv_api import PsvApi
from app.v1.modules.bot.pricing_fetch.stock_material_pricing import (
    _fetch_stock_details,
    _fetch_stock_list,
)

logger = logging.getLogger(__name__)

QUERY_KEY = "query"


def query_of(task_payload: Dict[str, Any]) -> str:
    query = " ".join(str(task_payload.get(QUERY_KEY) or "").split())
    if not query:
        raise ValueError(
            f"Task payload must include '{QUERY_KEY}' as the stock material "
            "name to search for"
        )
    return query


def _search_stock_material(
    page: Page, task_payload: Dict[str, Any]
) -> FetchResult:
    # Searches every stock (no inventory or other filter), like typing the
    # query into the Name column filter of Pricing > Stock Definition.
    query = query_of(task_payload)
    logger.info("Searching PSV stock materials named like '%s'", query)
    api = PsvApi(page)
    stocks = _fetch_stock_list(api, None, name_query=query)
    if not stocks:
        return [], [], {QUERY_KEY: query}
    rows, failed = _fetch_stock_details(api, stocks, None, name_query=query)
    return rows, failed, {QUERY_KEY: query}


def run_stock_material_search_flow(
    tenant_credentials: Dict[str, Any],
    task_payload: Dict[str, Any],
) -> Dict[str, Any]:
    return run_pricing_flow(
        "Stock material search",
        _search_stock_material,
        tenant_credentials,
        task_payload,
    )
