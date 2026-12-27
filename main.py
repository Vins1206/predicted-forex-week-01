"""Sandbox entrypoint for predicted-forex-week-01 (Python 3.13, stdlib only).

The grading sandbox has no network and takes no secrets.  Its whole job is
to hand the signed bind receipt to the scorer byte for byte: copy
PREDICTED.json from the repository root (/bot) to /output/PREDICTED.json.
Live trading happens outside the sandbox, in bot.py, on the entrant's own
machine.  Nothing else this program writes is scored, so it writes nothing
else.
"""

from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import re
import sys

NONCE_RE = re.compile(r"^mf1:[a-z2-7]{40}$")
MAX_RECEIPT_BYTES = 16_384  # the scorer's bind_file size cap


def validate_receipt(raw: bytes) -> None:
    """Fail loudly here rather than score zero at the deadline reading.

    Checks the same shape the bind_file gate checks: UTF-8 JSON within
    the size cap, a handle, an mf1: bind nonce on the order, and a
    signed receipt naming the same nonce.  The bytes themselves are
    never rewritten -- the signature covers them as issued.
    """
    if len(raw) > MAX_RECEIPT_BYTES:
        raise ValueError(f"PREDICTED.json is {len(raw)} bytes, over the cap")
    document = json.loads(raw.decode("utf-8"))
    if not document.get("handle"):
        raise ValueError("PREDICTED.json has no handle")
    order = document.get("order") or {}
    receipt = document.get("receipt") or {}
    nonce = order.get("client_order_id") or ""
    if not NONCE_RE.match(nonce):
        raise ValueError("bind order carries no mf1:<base32> nonce")
    if receipt.get("client_order_id") != nonce:
        raise ValueError("receipt nonce does not match the bind order")
    if not receipt.get("signature"):
        raise ValueError("receipt is unsigned")


def copy_receipt(bot_dir: Path, output_dir: Path) -> Path:
    """Validate the bind receipt, copy it byte for byte, verify the copy."""
    source = bot_dir / "PREDICTED.json"
    if not source.is_file():
        raise FileNotFoundError(f"PREDICTED.json not found in {bot_dir}")
    raw = source.read_bytes()
    validate_receipt(raw)
    output_dir.mkdir(parents=True, exist_ok=True)
    target = output_dir / "PREDICTED.json"
    target.write_bytes(raw)
    if hashlib.sha256(target.read_bytes()).digest() != hashlib.sha256(raw).digest():
        raise OSError("copied PREDICTED.json does not match the source bytes")
    return target


def main() -> int:
    bot_dir = Path(os.environ.get("MAKEFUN_BOT_DIR", "/bot"))
    output_dir = Path(os.environ.get("MAKEFUN_OUTPUT_DIR", "/output"))
    try:
        copy_receipt(bot_dir, output_dir)
    except (OSError, ValueError) as exc:
        print(f"could not copy PREDICTED.json: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
