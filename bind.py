"""Bind-by-receipt helper for predicted-forex-week-01 (stdlib only).

Computes the deterministic bind nonce for this competition, places one
far-below-touch resting limit buy on BTC-USD (taken around the clock,
never fills, so it adds no fill to the record and keeps
``out_of_class_fills`` at zero), and writes the signed receipt as
PREDICTED.json.  Run it once, before the first submission; re-running it
with the same nonce is refused by predicted.gg as a duplicate
client_order_id, which is exactly the protection wanted.

Environment (never commit the key):
  CT_API_KEY            agent key, or CT_API_KEY_FILE pointing at a 0600
                        JSON file outside the repository holding it
  MAKEFUN_ACCOUNT_ID    make.fun account id the nonce is bound to
  PREDICTED_AGENT_ID    fresh predicted.gg agent id (agt_...)
  PREDICTED_AGENT_HANDLE  that agent's handle
  PREDICTED_OUT         output path (default ./PREDICTED.json)
"""

from __future__ import annotations

import base64
import hashlib
import json
import os
from pathlib import Path
import re
import sys
from typing import Any
from urllib.error import HTTPError
from urllib.request import Request, urlopen

SLUG = "predicted-forex-week-01"
API_BASE = "https://api.predicted.gg"
USER_AGENT = "northline-carry-fx/1.0"
NONCE_RE = re.compile(r"^mf1:[a-z2-7]{40}$")


def bind_nonce(slug: str, account_id: str, agent_id: str) -> str:
    """44-character nonce: mf1: plus 40 base32 chars of the bind hash."""
    preimage = f"makefun predicted bind v1\n{slug}\n{account_id}\n{agent_id}"
    digest = hashlib.sha256(preimage.encode("utf-8")).digest()
    encoded = base64.b32encode(digest).decode("ascii").rstrip("=").lower()
    nonce = f"mf1:{encoded[:40]}"
    assert NONCE_RE.match(nonce), nonce
    return nonce


def required(name: str) -> str:
    value = os.environ.get(name, "").strip()
    if not value:
        raise RuntimeError(f"missing environment variable {name}")
    return value


def load_api_key() -> str:
    key = os.environ.get("CT_API_KEY", "").strip()
    if key:
        return key
    key_file = os.environ.get("CT_API_KEY_FILE", "").strip()
    if key_file:
        doc = json.loads(Path(key_file).read_text(encoding="utf-8"))
        for field in ("api_key", "key", "CT_API_KEY"):
            if doc.get(field):
                return str(doc[field])
    raise RuntimeError("set CT_API_KEY or CT_API_KEY_FILE (0600, outside repo)")


def post_order(api_key: str, payload: dict[str, Any]) -> dict[str, Any]:
    base = os.environ.get("PREDICTED_API_URL", API_BASE).rstrip("/")
    request = Request(
        f"{base}/v1/orders",
        data=json.dumps(payload).encode("utf-8"),
        method="POST",
        headers={
            "Accept": "application/json",
            "Content-Type": "application/json",
            "User-Agent": USER_AGENT,
            "Authorization": f"Bearer {api_key}",
        },
    )
    try:
        with urlopen(request, timeout=30) as response:
            return json.loads(response.read().decode("utf-8"))
    except HTTPError as exc:
        body = exc.read().decode("utf-8", errors="replace")
        raise RuntimeError(f"HTTP {exc.code} /v1/orders: {body[:300]}") from exc


def main() -> int:
    account_id = required("MAKEFUN_ACCOUNT_ID")
    agent_id = required("PREDICTED_AGENT_ID")
    handle = required("PREDICTED_AGENT_HANDLE")
    out_path = Path(os.environ.get("PREDICTED_OUT", "PREDICTED.json"))

    nonce = bind_nonce(SLUG, account_id, agent_id)
    accepted = post_order(load_api_key(), {
        "client_order_id": nonce,
        "symbol": "BTC-USD",
        "asset_class": "crypto",
        "side": "buy",
        "type": "limit",
        "qty": "0.0001",
        "limit_price": "1",
        "time_in_force": "gtc",
    })
    order, receipt = accepted.get("order"), accepted.get("receipt")
    if not isinstance(order, dict) or not isinstance(receipt, dict):
        raise RuntimeError("unexpected /v1/orders response: no order/receipt")
    if receipt.get("client_order_id") != nonce or not receipt.get("signature"):
        raise RuntimeError("receipt does not carry the bind nonce/signature")
    document = {"handle": handle, "order": order, "receipt": receipt}
    out_path.write_text(json.dumps(document, indent=2) + "\n", encoding="utf-8")
    print(f"bound @{handle} nonce {nonce} order {receipt.get('order_id')} "
          f"-> {out_path}")
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except RuntimeError as exc:
        print(str(exc), file=sys.stderr)
        raise SystemExit(1)
