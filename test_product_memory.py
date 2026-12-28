"""
Manual tester for the product_history_memory task — runs the same
run_product_history_memory_flow() the queue worker calls, without the
queue, Mongo, or result callback.

Usage:
    python test_product_memory.py                 # testdata.json case 1
    python test_product_memory.py 2               # testdata.json case 2
    python test_product_memory.py 1 --headed      # watch the browser

The full result is printed as a summary and saved to
product_memory_<case>.json (ignored by git via *.json).
"""

import json
import logging
import os
import sys
import time
from pathlib import Path
from typing import Any, Dict

from dotenv import load_dotenv

load_dotenv()

# Must be set before app config is imported — config reads env at import.
os.environ["PRINTSMITH_HEADLESS"] = (
    "false" if "--headed" in sys.argv else "true"
)

TESTDATA = Path("app/v1/modules/bot/testdata.json")

logger = logging.getLogger(__name__)


def _credentials(payload: Dict[str, Any]) -> Dict[str, str]:
    raw = payload.get("tenant_credentials") or {}
    return {
        "printsmith_url": raw.get("printsmith_url", ""),
        "username": raw.get("printsmith_username", ""),
        "password": raw.get("printsmith_password", ""),
        "company": raw.get("printsmith_company", ""),
    }


def _print_summary(result: Dict[str, Any]) -> None:
    print("\n--- Result ---")
    print(f"  status  : {result.get('status')}")
    print(f"  message : {result.get('message')}")
    for product in result.get("data") or []:
        estimates = product["estimates"]
        print(
            f"\n  {product['product']} {product['search_terms']}: "
            f"{len(estimates)} read of {product['total_matches']} matches"
        )
        for estimate in estimates:
            print(
                f"    #{estimate['estimate_number']} "
                f"{estimate['created_date']} {estimate['status']:<8} "
                f"{estimate['title']!r}"
            )
            for job in estimate["requirements"]:
                charges = ", ".join(
                    charge["charge_name"] for charge in job["job_charges"]
                )
                print(
                    f"       [{job['sub_product']}] "
                    f"{job['job_method']} | qty={job['quantity']} "
                    f"| {job['size']} {job['sides']} | "
                    f"{job['stock_search']!r} | charges: {charges} "
                    f"| sublet: {job['sublet']}"
                )
    for failure in result.get("failed") or []:
        print(f"  [FAILED] {failure}")


def main() -> int:
    case = next((arg for arg in sys.argv[1:] if arg.isdigit()), "1")
    with TESTDATA.open(encoding="utf-8") as testdata_file:
        payload = json.load(testdata_file)["product_history_memory"][case]

    from app.v1.modules.bot.etimate_history.product_history_memory import (
        run_product_history_memory_flow,
    )

    started_at = time.monotonic()
    result = run_product_history_memory_flow(_credentials(payload), payload)
    elapsed = time.monotonic() - started_at

    _print_summary(result)
    output_path = Path(f"product_memory_{case}.json")
    output_path.write_text(
        json.dumps(result, indent=2, default=str), encoding="utf-8"
    )
    print(f"\n  [INFO] Took {elapsed:.1f}s — saved {output_path.resolve()}")
    return 0 if result.get("status") == "success" else 1


if __name__ == "__main__":
    sys.exit(main())
