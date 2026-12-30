"""Manual smoke-test script for Stage 3 enrichment + Gemini judge.

Usage:
    .venv\\Scripts\\python.exe try_judge.py "Stripe" stripe.com
"""

from __future__ import annotations

import argparse
import json

from app.enrich import collect_all_signals
from app.judge import judge_company


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Run enrichment + Gemini 2.5 Flash judge and print the verdict as JSON."
    )
    parser.add_argument("company_name", help="Company name, e.g. 'Stripe'")
    parser.add_argument("domain", help="Company domain or URL, e.g. stripe.com")
    args = parser.parse_args()

    signals = collect_all_signals(args.company_name, args.domain)
    result = judge_company(args.company_name, args.domain, signals)

    output = {
        "company": args.company_name,
        "domain": args.domain,
        "signals": [
            {"source": s["source"], "status": s["status"], "error": s["error"]}
            for s in signals
        ],
        "judge": result.model_dump(),
    }
    print(json.dumps(output, indent=2))


if __name__ == "__main__":
    main()
