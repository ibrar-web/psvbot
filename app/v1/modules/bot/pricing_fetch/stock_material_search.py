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
# How many stocks matched before the MAX_MATCHES cap; always sent.
TOTAL_MATCHES_KEY = "total_matches"
# Sent only when the full query matched nothing and the phrase fallback ran:
# fuzzy is True and fuzzy_queries lists the phrases that matched (empty if
# none did).
FUZZY_KEY = "fuzzy"
FUZZY_QUERIES_KEY = "fuzzy_queries"

# Matches are ranked by similarity and capped in total, since every returned
# stock costs a (slow) details request.
MAX_MATCHES = 30
# Shorter phrases match too many unrelated stocks (e.g. "100%" alone).
MIN_PHRASE_WORDS = 2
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


def _phrase_tiers(query: str) -> List[List[str]]:
    """Return the query's shorter runs of consecutive words, by length.

    Longest phrases come first, as they are the most specific. For
    "Old Council Tree 100% Rag":
    ["Old Council Tree 100%", "Council Tree 100% Rag"],
    ["Old Council Tree", "Council Tree 100%", "Tree 100% Rag"],
    ["Old Council", "Council Tree", "Tree 100%", "100% Rag"].
    """
    words = query.split()
    return [
        [
            " ".join(words[start:start + length])
            for start in range(len(words) - length + 1)
        ]
        for length in range(len(words) - 1, MIN_PHRASE_WORDS - 1, -1)
    ]


def _similarity(query: str, name: str) -> float:
    query_words = {word.casefold() for word in _words_of(query)}
    name_folded = name.casefold()
    word_hits = sum(word in name_folded for word in query_words)
    word_score = word_hits / len(query_words) if query_words else 0.0
    ratio = SequenceMatcher(None, query.casefold(), name_folded).ratio()
    return 0.6 * word_score + 0.4 * ratio


def _rank_matches(
    query: str, stocks: List[Dict[str, Any]]
) -> List[Dict[str, Any]]:
    """Return the distinct stocks, closest to the query first."""
    unique_stocks = {stock["id"]: stock for stock in stocks}
    return sorted(
        unique_stocks.values(),
        key=lambda stock: _similarity(query, stock.get("name") or ""),
        reverse=True,
    )


def _fuzzy_search(
    api: PsvApi, query: str
) -> Tuple[List[Dict[str, Any]], List[str]]:
    """Return (stocks, phrases that matched) for a query PSV missed.

    Tries the longest phrases first and stops at the first length where any
    phrase matches, keeping every phrase of that length that matched. Only
    phrases of at least MIN_PHRASE_WORDS words are tried: single words such
    as "100%" or "Old" match many unrelated stocks.
    """
    for phrases in _phrase_tiers(query):
        stocks: List[Dict[str, Any]] = []
        matched_phrases = []
        for phrase in phrases:
            phrase_stocks = _fetch_stock_list(api, None, name_query=phrase)
            if phrase_stocks:
                logger.info(
                    "Fuzzy: '%s' matched %s stocks", phrase, len(phrase_stocks)
                )
                stocks.extend(phrase_stocks)
                matched_phrases.append(phrase)
        if matched_phrases:
            return stocks, matched_phrases
    return [], []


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
    }
    matched_queries = [query]
    stocks = _fetch_stock_list(api, None, name_query=query)
    if not stocks:
        logger.info("No exact match for '%s', trying fuzzy search", query)
        stocks, matched_queries = _fuzzy_search(api, query)
        extra.update({FUZZY_KEY: True, FUZZY_QUERIES_KEY: matched_queries})

    ranked = _rank_matches(query, stocks)
    extra[TOTAL_MATCHES_KEY] = len(ranked)
    if not ranked:
        logger.info("Fuzzy search found nothing for '%s'", query)
        return [], [], extra
    if len(ranked) > MAX_MATCHES:
        logger.info(
            "Keeping the %s closest of %s matches", MAX_MATCHES, len(ranked)
        )

    rows, failed = _fetch_stock_details(
        api, ranked[:MAX_MATCHES], None, name_queries=matched_queries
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
