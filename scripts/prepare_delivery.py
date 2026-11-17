#!/usr/bin/env python3
"""调用本机工作台的统一交付预检与生成入口。"""
import argparse
import json
from urllib.error import HTTPError
from urllib.request import Request, urlopen


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("item_id")
    parser.add_argument("--check-only", action="store_true")
    args = parser.parse_args()
    request = Request(f"http://127.0.0.1:18081/api/workbench/items/{args.item_id}/delivery/prepare",
                      data=json.dumps({"check_only": args.check_only}).encode(),
                      headers={"Content-Type": "application/json"})
    try:
        with urlopen(request, timeout=10) as response:
            result = json.load(response)
    except HTTPError as exc:
        result = {"valid": False, "issues": [json.load(exc).get("detail", str(exc))]}
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0 if result.get("valid") else 1


if __name__ == "__main__":
    raise SystemExit(main())
