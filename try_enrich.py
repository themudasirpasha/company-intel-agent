"""Manual smoke-test script for Stage 2 enrichment collectors.

Usage:
    .venv\\Scripts\\python.exe try_enrich.py "Stripe" stripe.com
"""

from __future__ import annotations

import argparse

from app.enrich import collect_all_signals


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Run the 3 enrichment signals for a company and print summaries."
    )
    parser.add_argument("company_name", help="Company name, e.g. 'Stripe'")
    parser.add_argument("domain", help="Company domain or URL, e.g. stripe.com")
    args = parser.parse_args()

    results = collect_all_signals(args.company_name, args.domain)
    for result in results:
        source = result["source"]
        status = result["status"].upper()
        duration = result["duration_ms"]
        print(f"\n=== {source} [{status}] ({duration} ms) ===")
        if result["status"] == "failed":
            print(f"Error: {result['error']}")
            continue

        preview = result["text"][:400].replace("\n", " ")
        if len(result["text"]) > 400:
            preview += "..."
        print(f"Length: {len(result['text'])} chars")
        print(f"Preview: {preview}")


if __name__ == "__main__":
    main()
