"""Owner-invoked single-device MIoT Spec fetcher & binder (never lists locks or other devices)."""

import argparse
import json
from pathlib import Path
from urllib.parse import urlencode
from urllib.request import Request, urlopen

from tools.miot_device import FORBIDDEN_CATEGORIES, sanitize_spec


_SPEC_ALL = "https://miot-spec.org/miot-spec-v2/instances?status=released"
_SPEC_ONE = "https://miot-spec.org/miot-spec-v2/instance"


def fetch_public_spec(model):
    """Fetch and sanitize the official public MIoT-Spec v2 JSON for a given Xiaomi model string."""
    req = Request(_SPEC_ALL, headers={"User-Agent": "pineacam-l3/1.0"})
    with urlopen(req, timeout=15) as resp:
        catalog = json.loads(resp.read().decode("utf-8"))
    instances = [item for item in catalog.get("instances", []) if item.get("model") == model]
    if not instances:
        raise ValueError(f"model not found in public miot-spec: {model}")
    urn = instances[-1]["type"]
    detail_req = Request(_SPEC_ONE + "?" + urlencode({"type": urn}),
                         headers={"User-Agent": "pineacam-l3/1.0"})
    with urlopen(detail_req, timeout=15) as resp:
        raw = json.loads(resp.read().decode("utf-8"))
    return sanitize_spec(raw)


def main():
    parser = argparse.ArgumentParser(description="Fetch sanitized public MIoT-Spec for one non-security model.")
    parser.add_argument("--model", required=True, help="Exact Xiaomi model string, e.g. hyd.airer.znlyj1")
    parser.add_argument("--alias", required=True, help="Safe lowercase alias, e.g. balcony_airer")
    parser.add_argument("--label", required=True, help="Chinese label, e.g. 阳台晾衣架")
    parser.add_argument("--category", required=True, help="Non-security category, e.g. airer")
    parser.add_argument("--out", type=Path, help="Optional output JSON path")
    args = parser.parse_args()
    if args.category in FORBIDDEN_CATEGORIES:
        raise SystemExit(f"forbidden category: {args.category}")
    spec = fetch_public_spec(args.model)
    entry = {"alias": args.alias, "label": args.label, "category": args.category, "spec": spec}
    encoded = json.dumps(entry, ensure_ascii=False, indent=2)
    if args.out:
        args.out.write_text(encoded + "\n", encoding="utf-8")
    else:
        print(encoded)


if __name__ == "__main__":
    main()
