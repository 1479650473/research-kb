"""Run two deterministic examples using artificial scores."""

import argparse
from decimal import Decimal
import json


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("mode", choices=["compare", "check"])
    args = parser.parse_args()
    baseline = Decimal("0.50")
    candidate = Decimal("0.60")
    result = {"excess_pp": int((candidate - baseline) * 100)} if args.mode == "compare" else {
        "baseline_in_range": 0 <= baseline <= 1,
    }
    print(json.dumps(result))


if __name__ == "__main__":
    main()
