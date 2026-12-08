"""Product history memory: for each product (Name Tags, Banners, ...),
find the latest estimates whose Title matches it and read what they
used — job method, stock (substrate), size, sides, quantity and job
charges — so the agent has the tenant's own history as context.

API-only, no UI clicking: the Estimate History grid and each record are
read through the same PSV REST calls the web app makes (confirmed live):

- estimatehistory/estimateHistoryData: the grid. Title filter is
  filterList [{"fieldName": "invoiceTitle", ...}], a substring match.
  Calling it directly doesn't touch the user's saved grid preferences.
- invoice/getInvoice?type=E: the full estimate (jobs, stock, charges).
  It LOCKS the record, exactly like opening it in the UI, so every
  successful read is released right after with invoice/unlockRecords.
  A record someone else has locked returns HTTP 500 and is skipped.
"""

import logging
import re
from datetime import date
from typing import Any, Dict, Iterable, List, Optional, Tuple

from playwright.sync_api import Page

from app.v1.modules.bot.pricing_fetch.flow_runner import (
    FetchResult,
    run_pricing_flow,
)
from app.v1.modules.bot.pricing_fetch.psv_api import (
    PsvApi,
    index_jsog_objects,
    resolve_jsog_ref,
)

logger = logging.getLogger(__name__)

PRODUCTS_KEY = "products"
DATE_FROM_KEY = "date_from"
DATE_TO_KEY = "date_to"
LIMIT_KEY = "limit_per_product"
STATUSES_KEY = "statuses"

DEFAULT_PRODUCTS = ["Name Tags", "Banners", "Posters", "Menus", "Brochures"]
DEFAULT_LIMIT_PER_PRODUCT = 6
MAX_LIMIT_PER_PRODUCT = 200
GRID_PAGE_SIZE = 50
# Bounds how many records are locked at once: each batch is read, then
# released before the next batch is read.
DETAIL_BATCH_SIZE = 8
DETAIL_CONCURRENCY = 4

GRID_PATH = "estimatehistory/estimateHistoryData?accountId=0&isWalkIn=true"
GET_ESTIMATE_PATH = (
    "invoice/getInvoice?type=E&invoicenumber={number}&changeTaxTable=false"
)
UNLOCK_PATH = "invoice/unlockRecords?className={class_name}&id={record_id}"

AUTO_CHARGE_SOURCES = (("fromPress", "press"), ("fromStock", "stock"))
NO_PRINT_METHODS = ("charges only", "sublet", "multi-part")
NON_ALNUM = re.compile(r"[^a-z0-9]+")


# ----------------------------------------------------------------------
# Payload parsing
# ----------------------------------------------------------------------


def _default_search_term(product_name: str) -> str:
    # Title filter is a substring match, so the singular ("banner") also
    # finds "Banners", "Bannerstand", "Roll-up Banner", ...
    term = " ".join(product_name.split()).lower()
    if len(term) > 3 and term.endswith("s") and not term.endswith("ss"):
        term = term[:-1]
    return term


def _parse_product(raw: Any) -> Optional[Dict[str, Any]]:
    if isinstance(raw, str):
        raw = {"name": raw}
    if not isinstance(raw, dict):
        return None
    name = " ".join(str(raw.get("name") or "").split())
    if not name:
        return None
    terms = [
        " ".join(str(term).split())
        for term in raw.get("search_terms") or []
        if str(term).strip()
    ]
    return {
        "name": name,
        "search_terms": terms or [_default_search_term(name)],
    }


def products_of(task_payload: Dict[str, Any]) -> List[Dict[str, Any]]:
    """Products from the payload ("Banners" or {"name", "search_terms"}),
    falling back to DEFAULT_PRODUCTS when none are sent.
    """
    raw_products = task_payload.get(PRODUCTS_KEY) or DEFAULT_PRODUCTS
    products = [_parse_product(raw) for raw in raw_products]
    return [product for product in products if product is not None]


def _parse_date(value: Any, key: str) -> Optional[date]:
    text = str(value or "").strip()
    if not text:
        return None
    try:
        return date.fromisoformat(text[:10])
    except ValueError as exc:
        raise ValueError(f"'{key}' must be YYYY-MM-DD, got '{text}'") from exc


def _limit_of(task_payload: Dict[str, Any]) -> int:
    raw = task_payload.get(LIMIT_KEY)
    if raw in (None, ""):
        return DEFAULT_LIMIT_PER_PRODUCT
    try:
        limit = int(raw)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"'{LIMIT_KEY}' must be a number") from exc
    return max(1, min(limit, MAX_LIMIT_PER_PRODUCT))


def _statuses_of(task_payload: Dict[str, Any]) -> List[str]:
    return [
        str(status).strip().casefold()
        for status in task_payload.get(STATUSES_KEY) or []
        if str(status).strip()
    ]


# ----------------------------------------------------------------------
# Estimate History grid
# ----------------------------------------------------------------------


def _psv_date(value: Any) -> Optional[date]:
    # PSV dates are {"day", "month", "year"} with a 0-based month.
    if not isinstance(value, dict) or not value.get("year"):
        return None
    return date(value["year"], value["month"] + 1, value["day"])


def _grid_body(term: str, skip: int, status: Optional[str]) -> Dict:
    filters = [{"fieldName": "invoiceTitle", "fieldValue": term}]
    if status:
        filters.append({"fieldName": "status", "fieldValue": status})
    return {
        "gridInfo": {
            "sortField": "orderedDate",
            "sortDir": "desc",
            "take": GRID_PAGE_SIZE,
            "skip": skip,
            "pageSize": 0,
            "filterList": filters,
            "top": 0,
        }
    }


def _grid_rows(
    api: PsvApi, term: str, status: Optional[str]
) -> Iterable[Tuple[Dict[str, Any], int]]:
    """Yield (row, total matches) newest-created first, page by page."""
    skip = 0
    while True:
        page = api.post(GRID_PATH, _grid_body(term, skip, status))
        rows = page.get("estimates") or []
        total = int(page.get("filteredTotalEstimatesCount") or 0)
        for row in rows:
            yield row, total
        skip += len(rows)
        if not rows or skip >= total:
            return


def _search_term(
    api: PsvApi,
    term: str,
    *,
    limit: int,
    date_from: Optional[date],
    date_to: Optional[date],
    statuses: List[str],
) -> Tuple[List[Dict[str, Any]], int]:
    """Latest grid rows for one Title term inside the date window.

    The date-range filter isn't sent to PSV (it rejects it); rows come
    sorted by Created date instead, so paging stops at date_from.
    A single status is filtered server side, several client side.
    """
    server_status = statuses[0].title() if len(statuses) == 1 else None
    matches: List[Dict[str, Any]] = []
    total = 0
    for row, total in _grid_rows(api, term, server_status):
        created = _psv_date(row.get("orderedDate"))
        if date_from and created and created < date_from:
            break
        if date_to and created and created > date_to:
            continue
        if statuses and str(row.get("status") or "").casefold() not in (
            statuses
        ):
            continue
        matches.append(row)
        if len(matches) >= limit:
            break
    logger.info(
        "Title '%s': %s PSV matches, kept %s", term, total, len(matches)
    )
    return matches, total


def _find_product_estimates(
    api: PsvApi, product: Dict[str, Any], **search: Any
) -> Tuple[List[Dict[str, Any]], int]:
    """Union of every search term's rows, newest first, capped at limit."""
    by_number: Dict[str, Dict[str, Any]] = {}
    total = 0
    for term in product["search_terms"]:
        rows, term_total = _search_term(api, term, **search)
        total += term_total
        for row in rows:
            by_number.setdefault(str(row.get("invoiceNumber")), row)
    newest_first = sorted(
        by_number.values(),
        key=lambda row: _psv_date(row.get("orderedDate")) or date.min,
        reverse=True,
    )
    return newest_first[: search["limit"]], total


# ----------------------------------------------------------------------
# Estimate details (getInvoice) -> memory shape
# ----------------------------------------------------------------------


def _name_of(item: Any, objects: Dict[str, Dict[str, Any]]) -> str:
    resolved = resolve_jsog_ref(item, objects)
    return " ".join(str(resolved.get("name") or "").split())


def _charge_entry(
    charge: Dict[str, Any], objects: Dict[str, Dict[str, Any]]
) -> Dict[str, Any]:
    definition = resolve_jsog_ref(charge.get("chargeDefinition"), objects)
    description = " ".join(str(charge.get("description") or "").split())
    # The definition name is what create_estimate searches to add the
    # charge; the description is often the same text but can be edited.
    entry = {
        "charge_name": _name_of(definition, objects) or description,
        "category": _name_of(definition.get("parent"), objects),
        "quantity": charge.get("quantity"),
        "charge_price": charge.get("price"),
    }
    if description and description != entry["charge_name"]:
        entry["description"] = description
    return entry


def _split_charges(
    charges: List[Any], objects: Dict[str, Dict[str, Any]]
) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]]]:
    """(job_charges, auto_charges). Press/stock-level charges are added
    by PSV automatically (the "P"/"S" badge in the UI), so they're kept
    apart from the charges someone chose to add.
    """
    job_charges, auto_charges = [], []
    for raw_charge in charges or []:
        charge = resolve_jsog_ref(raw_charge, objects)
        entry = _charge_entry(charge, objects)
        source = next(
            (name for key, name in AUTO_CHARGE_SOURCES if charge.get(key)),
            None,
        )
        if source:
            auto_charges.append({**entry, "source": source})
        else:
            job_charges.append(entry)
    return job_charges, auto_charges


def _job_entry(
    job: Dict[str, Any], objects: Dict[str, Dict[str, Any]]
) -> Dict[str, Any]:
    method = resolve_jsog_ref(job.get("pricingMethod"), objects)
    job_method = str(method.get("title") or "").strip()
    is_print = not job_method.lower().startswith(NO_PRINT_METHODS)
    stock = resolve_jsog_ref(job.get("stock"), objects)
    pricing = resolve_jsog_ref(job.get("pricingRecord"), objects)
    job_charges, auto_charges = _split_charges(job.get("charges"), objects)
    entry: Dict[str, Any] = {
        "job_name": f"Job-{job.get('jobIndex')}",
        "job_method": job_method,
        "description": str(job.get("description") or "").strip(),
        "stock_search": (
            _name_of(stock, objects)
            or " ".join(str(job.get("stockName") or "").split())
        ),
        "quantity": job.get("qtyOrdered"),
        "size": _name_of(job.get("finishSize"), objects),
        "sides": (
            ("Simplex" if job.get("singleSided") else "Duplex")
            if is_print
            else ""
        ),
        "price": pricing.get("totalPrice"),
        "job_charges": job_charges,
        "auto_charges": auto_charges,
    }
    children = [
        resolve_jsog_ref(child, objects) for child in job.get("children") or []
    ]
    if children:
        entry["parts"] = [_job_entry(child, objects) for child in children]
    return entry


def _estimate_entry(
    estimate: Dict[str, Any], row: Dict[str, Any]
) -> Dict[str, Any]:
    objects = index_jsog_objects(estimate)
    created = _psv_date(estimate.get("orderedDate"))
    direct_charges, _ = _split_charges(estimate.get("charges"), objects)
    jobs = [resolve_jsog_ref(job, objects) for job in estimate.get("jobs")]
    return {
        "estimate_number": str(estimate.get("invoiceNumber") or ""),
        "title": str(estimate.get("name") or "").strip(),
        "status": row.get("status") or estimate.get("status"),
        "account": _account_name(estimate.get("account"), objects),
        "created_date": created.isoformat() if created else None,
        "converted_invoice_no": estimate.get("convertedInvoiceNo") or None,
        "grand_total": estimate.get("grandTotal"),
        "requirements": [_job_entry(job, objects) for job in jobs],
        "direct_charges": direct_charges,
    }


def _account_name(
    account: Any, objects: Dict[str, Dict[str, Any]]
) -> str:
    resolved = resolve_jsog_ref(account, objects)
    return " ".join(str(resolved.get("title") or "").split())


def _unlock(api: PsvApi, estimates: List[Dict[str, Any]]) -> None:
    paths = [
        UNLOCK_PATH.format(
            class_name=estimate.get("classType") or "Estimate",
            record_id=estimate["id"],
        )
        for estimate in estimates
        if estimate.get("id")
    ]
    if not paths:
        return
    results = api.get_many(paths, concurrency=DETAIL_CONCURRENCY)
    still_locked = [
        path for path, result in zip(paths, results) if not result["ok"]
    ]
    if still_locked:
        logger.warning(
            "Could not release %s lock(s): %s",
            len(still_locked),
            still_locked,
        )


def _read_batch(
    api: PsvApi, numbers: List[str]
) -> Tuple[Dict[str, Dict[str, Any]], List[Dict[str, Any]]]:
    paths = [GET_ESTIMATE_PATH.format(number=number) for number in numbers]
    results = api.get_many(paths, concurrency=DETAIL_CONCURRENCY)
    fetched, failed = {}, []
    for number, result in zip(numbers, results):
        if result["ok"]:
            fetched[number] = result["data"]
        else:
            # HTTP 500 here usually means another user has it open.
            failed.append(
                {"estimate_number": number, "reason": result["reason"]}
            )
    _unlock(api, list(fetched.values()))
    return fetched, failed


def _read_estimates(
    api: PsvApi, rows_by_number: Dict[str, Dict[str, Any]]
) -> Tuple[Dict[str, Dict[str, Any]], List[Dict[str, Any]]]:
    """Read each estimate once (a title can match several products),
    in small batches so only a few records are locked at a time.
    """
    numbers = list(rows_by_number)
    entries: Dict[str, Dict[str, Any]] = {}
    failed: List[Dict[str, Any]] = []
    for start in range(0, len(numbers), DETAIL_BATCH_SIZE):
        batch = numbers[start: start + DETAIL_BATCH_SIZE]
        fetched, batch_failed = _read_batch(api, batch)
        failed.extend(batch_failed)
        for number, estimate in fetched.items():
            entries[number] = _estimate_entry(
                estimate, rows_by_number[number]
            )
    logger.info(
        "Read %s estimate(s), %s failed", len(entries), len(failed)
    )
    return entries, failed


# ----------------------------------------------------------------------
# Job-level matching
# ----------------------------------------------------------------------


def _normalize(text: str) -> str:
    return NON_ALNUM.sub(" ", str(text or "").casefold()).strip()


def _mentions(text: str, terms: List[str]) -> bool:
    """True if any term appears in text, ignoring case, punctuation and
    spacing ("Name-Tags" and "nametags" both mention "name tag").
    """
    words = _normalize(text)
    compact = words.replace(" ", "")
    for term in terms:
        term_words = _normalize(term)
        if term_words and (
            term_words in words or term_words.replace(" ", "") in compact
        ):
            return True
    return False


def _job_mentions(job: Dict[str, Any], terms: List[str]) -> bool:
    # A Multi-Part job counts when any of its parts is the product.
    return _mentions(job.get("description", ""), terms) or any(
        _job_mentions(part, terms) for part in job.get("parts") or []
    )


def _product_view(
    estimate: Dict[str, Any], terms: List[str]
) -> Dict[str, Any]:
    """The estimate as seen for one product: only the jobs whose
    description mentions it. A title like "Badges + roll up banner"
    holds a badge job and a banner job, and each belongs to a different
    product's memory.

    When no job description mentions the product (descriptions such as
    "Large Format" are common), every job is kept and marked
    "title_only": a single job is still that product, several can't be
    told apart.
    """
    jobs = estimate["requirements"]
    matching = [job for job in jobs if _job_mentions(job, terms)]
    return {
        **estimate,
        "job_match": "description" if matching else "title_only",
        "jobs_total": len(jobs),
        "requirements": matching or jobs,
    }


# ----------------------------------------------------------------------
# Flow
# ----------------------------------------------------------------------


def _collect_product_memory(
    page: Page, task_payload: Dict[str, Any]
) -> FetchResult:
    products = products_of(task_payload)
    if not products:
        raise ValueError(f"'{PRODUCTS_KEY}' has no usable product names")
    search = {
        "limit": _limit_of(task_payload),
        "date_from": _parse_date(task_payload.get(DATE_FROM_KEY),
                                 DATE_FROM_KEY),
        "date_to": _parse_date(task_payload.get(DATE_TO_KEY), DATE_TO_KEY),
        "statuses": _statuses_of(task_payload),
    }
    logger.info(
        "Collecting product memory for %s product(s): %s",
        len(products),
        search,
    )

    api = PsvApi(page)
    rows_by_number: Dict[str, Dict[str, Any]] = {}
    matches_by_product = []
    for product in products:
        rows, total = _find_product_estimates(api, product, **search)
        numbers = [str(row.get("invoiceNumber")) for row in rows]
        for number, row in zip(numbers, rows):
            rows_by_number.setdefault(number, row)
        matches_by_product.append((product, numbers, total))

    entries, failed = _read_estimates(api, rows_by_number)
    product_rows = [
        {
            "product": product["name"],
            "search_terms": product["search_terms"],
            "total_matches": total,
            "estimates": [
                _product_view(entries[number], product["search_terms"])
                for number in numbers
                if number in entries
            ],
        }
        for product, numbers, total in matches_by_product
    ]
    extra = {
        DATE_FROM_KEY: _iso(search["date_from"]),
        DATE_TO_KEY: _iso(search["date_to"]),
        LIMIT_KEY: search["limit"],
        STATUSES_KEY: search["statuses"],
    }
    return product_rows, failed, extra


def _iso(value: Optional[date]) -> Optional[str]:
    return value.isoformat() if value else None


def run_product_history_memory_flow(
    tenant_credentials: Dict[str, Any],
    task_payload: Dict[str, Any],
) -> Dict[str, Any]:
    return run_pricing_flow(
        "Product history memory",
        _collect_product_memory,
        tenant_credentials,
        task_payload,
    )
