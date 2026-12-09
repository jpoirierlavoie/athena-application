"""Pre-deploy configuration checker CLI (`python -m scripts.check_config [--prod] [--json]`).

Delegates checks and inventory to `utils.config_checks` and `utils.deployment_inventory`.
"""

import argparse
import json
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from utils.config_checks import run_all  # noqa: E402
from utils.deployment_report import FAIL, OK, WARN, render_json  # noqa: E402


def _load_env() -> None:
    try:
        from dotenv import find_dotenv, load_dotenv

        load_dotenv(find_dotenv(usecwd=True))
    except ImportError:
        # python-dotenv is optional; skip .env loading when it is not installed.
        pass


def main() -> int:
    _load_env()
    parser = argparse.ArgumentParser(
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument(
        "--prod",
        action="store_true",
        help="Apply the production ruleset regardless of ENV.",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        help="Emit the report as JSON instead of text.",
    )
    args = parser.parse_args()

    is_prod = args.prod or os.environ.get("ENV") == "production"

    if args.json:
        rpt = run_all(is_prod)
        print(json.dumps(render_json(rpt), indent=2, ensure_ascii=False))
    else:
        print(
            "Pallas Athena config check  "
            f"(mode: {'production' if is_prod else 'development'})"
        )
        rpt = run_all(is_prod, printer=print)

    counts = rpt.counts()
    if not args.json:
        print("\nSummary")
        print("-------")
        print(
            f"  {counts[OK]} ok, {counts[WARN]} warning(s), "
            f"{counts[FAIL]} failure(s)"
        )
    if counts[FAIL]:
        if not args.json:
            print("\nRESULT: FAIL - resolve the failures above before deploying.")
        return 1
    if counts[WARN]:
        if not args.json:
            print(
                "\nRESULT: OK with warnings - review each warning; some are "
                "expected in local dev, and the fork-hygiene warnings are "
                "expected on the ORIGINAL deployment."
            )
        return 0
    if not args.json:
        print("\nRESULT: OK.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
