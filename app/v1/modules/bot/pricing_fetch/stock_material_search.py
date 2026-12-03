import logging
import re
from difflib import SequenceMatcher
from typing import Any, Dict, List, Tuple

from playwright.sync_api import Page

from app.v1.modules.bot.pricing_fetch.flow_runner import (
    FetchResult,
    run_pricing_flow,
)
from app.v1.modules.bot.pricing_fetch.pages.pricing_menu_page import (
    PricingMenuPage,
)
from app.v1.modules.bot.pricing_fetch.psv_api import PsvApi
from app.v1.modules.bot.pricing_fetch.stock_material_pricing import (
    _fetch_stock_details,
    _fetch_stock_list,
)

logger = logging.getLogger(__name__)

QUERY_KEY = "query"

# Fuzzy fallback: words shorter than this match too many stocks to be useful.
MIN_FUZZY_WORD_LENGTH = 3
# Fuzzy matches are ranked by similarity and capped, since every returned
# stock costs a (slow) details request.
MAX_FUZZY_MATCHES = 25
# Separators PSV stock names use between words, e.g. "100# Gloss/Cover 12x18".
WORD_SPLIT = re.compile(r"[\s/\\,;:|()\[\]_\-]+")


def query_of(task_payload: Dict[str, Any]) -> str:
    query = " ".join(str(task_payload.get(QUERY_KEY) or "").split())
    if not query:
        raise ValueError(
            f"Task payload must include '{QUERY_KEY}' as the stock material "
            "name to search for"
        )
    return query


def _words_of(query: str) -> List[str]:
    return [word for word in WORD_SPLIT.split(query) if word]


def _prefix_queries(query: str) -> List[str]:
    # "80# Gloss Text White" -> "80# Gloss Text", "80# Gloss": drops the
    # trailing words first, as names usually start with the most specific part.
    words = query.split()
    return [" ".join(words[:end]) for end in range(len(words) - 1, 1, -1)]


def _word_queries(query: str) -> List[str]:
    # Distinct words, longest (most distinctive) first.
    seen, words = set(), []
    for word in _words_of(query):
        key = word.casefold()
        if len(word) >= MIN_FUZZY_WORD_LENGTH and key not in seen:
            seen.add(key)
            words.append(word)
    return sorted(words, key=len, reverse=True)


def _similarity(query: str, name: str) -> float:
    query_words = {word.casefold() for word in _words_of(query)}
    name_folded = name.casefold()
    word_hits = sum(word in name_folded for word in query_words)
    word_score = word_hits / len(query_words) if query_words else 0.0
    ratio = SequenceMatcher(None, query.casefold(), name_folded).ratio()
    return 0.6 * word_score + 0.4 * ratio


def _rank_fuzzy_matches(
    query: str, stocks: Dict[int, Dict[str, Any]]
) -> List[Dict[str, Any]]:
    ranked = sorted(
        stocks.values(),
        key=lambda stock: _similarity(query, stock.get("name") or ""),
        reverse=True,
    )
    if len(ranked) > MAX_FUZZY_MATCHES:
        logger.info(
            "Keeping the %s closest of %s fuzzy matches",
            MAX_FUZZY_MATCHES,
            len(ranked),
        )
    return ranked[:MAX_FUZZY_MATCHES]


def _fuzzy_search(
    api: PsvApi, query: str
) -> Tuple[List[Dict[str, Any]], List[str]]:
    """Return (closest stocks, queries that matched) for a query PSV missed."""
    for prefix in _prefix_queries(query):
        stocks = _fetch_stock_list(api, None, name_query=prefix)
        if stocks:
            logger.info("Fuzzy: '%s' matched %s stocks", prefix, len(stocks))
            by_id = {stock["id"]: stock for stock in stocks}
            return _rank_fuzzy_matches(query, by_id), [prefix]

    # No shorter phrase matched, so gather what each word matches alone.
    by_id: Dict[int, Dict[str, Any]] = {}
    matched_queries = []
    for word in _word_queries(query):
        stocks = _fetch_stock_list(api, None, name_query=word)
        if stocks:
            logger.info("Fuzzy: '%s' matched %s stocks", word, len(stocks))
            matched_queries.append(word)
            for stock in stocks:
                by_id.setdefault(stock["id"], stock)
    return _rank_fuzzy_matches(query, by_id), matched_queries


def _search_stock_material(
    page: Page, task_payload: Dict[str, Any]
) -> FetchResult:
    # Searches every stock (no inventory or other filter), like typing the
    # query into the Name column filter of Pricing > Stock Definition.
    query = query_of(task_payload)
    logger.info("Searching PSV stock materials named like '%s'", query)

    # Saved grid filters on Stock Definition can hide stocks, so clear them
    # before searching.
    pricing_menu = PricingMenuPage(page)
    pricing_menu.open_stock_definition()
    filters_cleared = pricing_menu.clear_grid_filters()

    api = PsvApi(page)
    extra: Dict[str, Any] = {
        QUERY_KEY: query,
        "filters_cleared": filters_cleared,
        "fuzzy": False,
        "matched_queries": [query],
    }
    stocks = _fetch_stock_list(api, None, name_query=query)
    if not stocks:
        logger.info("No exact match for '%s', trying fuzzy search", query)
        stocks, matched_queries = _fuzzy_search(api, query)
        extra.update(fuzzy=True, matched_queries=matched_queries)
    if not stocks:
        logger.info("Fuzzy search found nothing for '%s'", query)
        return [], [], extra

    rows, failed = _fetch_stock_details(
        api, stocks, None, name_queries=extra["matched_queries"]
    )
    return rows, failed, extra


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
