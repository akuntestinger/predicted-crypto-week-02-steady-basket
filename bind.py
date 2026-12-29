"""Bind-by-receipt helper for predicted-crypto-week-02 (Python stdlib only).

Starter-kit pattern (predicted-perps-week-01), not yet run live for this race:
compute the deterministic bind nonce, place one far-below-touch resting limit
buy on BTC-USD (asset_class="crypto", qty="0.0001", limit_price="1",
time_in_force="gtc", client_order_id=nonce; never fills), unwrap the
OrderAccepted {order, receipt} response, and write PREDICTED.json at the repo
root as {handle, order, receipt}.

Dry-run is the default: it prints the nonce and the exact order request and
POSTs nothing. Pass --live to place the bind order.

Credentials only from the environment / private file, never committed:
  CT_API_KEY                    API key (or PREDICTED_PRIVATE_FILE JSON path)
  MAKEFUN_ACCOUNT_ID            make.fun account id
  PREDICTED_AGENT_ID            fresh predicted.gg agent id (agt_...)
  PREDICTED_AGENT_HANDLE        fresh predicted.gg agent handle
Optional: PREDICTED_API_URL / CT_API_URL (default https://api.predicted.gg),
COMPETITION_SLUG (default predicted-crypto-week-02), PREDICTED_OUT
(default ./PREDICTED.json beside this script).
"""

from __future__ import annotations

import argparse
import base64
import hashlib
import json
import os
from pathlib import Path
import sys
from typing import Any
from urllib.error import HTTPError
from urllib.request import Request, urlopen

USER_AGENT = "predicted-crypto-week-02-steady-basket"
DEFAULT_SLUG = "predicted-crypto-week-02"


def compute_bind_nonce(slug: str, makefun_account_id: str, agent_id: str) -> str:
    """Return the 44-char bind nonce matching ^mf1:[a-z2-7]{40}$.

    "mf1:" + first 40 chars of lowercase unpadded RFC4648 base32 of
    sha256("makefun predicted bind v1\\n" + slug + "\\n" + account + "\\n" + agent).
    """
    preimage = f"makefun predicted bind v1\n{slug}\n{makefun_account_id}\n{agent_id}".encode("utf-8")
    digest = hashlib.sha256(preimage).digest()
    encoded = base64.b32encode(digest).decode("ascii").rstrip("=").lower()
    return f"mf1:{encoded[:40]}"


def load_api_key() -> str:
    key = os.environ.get("CT_API_KEY", "").strip()
    if key:
        return key
    private_path = os.environ.get("PREDICTED_PRIVATE_FILE", "").strip()
    if private_path:
        doc = json.loads(Path(private_path).read_text(encoding="utf-8"))
        for field in ("CT_API_KEY", "api_key", "apiKey", "key"):
            if isinstance(doc, dict) and str(doc.get(field, "")).strip():
                return str(doc[field]).strip()
    raise RuntimeError("Missing API key: set CT_API_KEY or PREDICTED_PRIVATE_FILE (never commit it)")


def api_json(base_url: str, api_key: str, path: str, payload: dict[str, Any]) -> dict[str, Any]:
    req = Request(f"{base_url.rstrip('/')}{path}", data=json.dumps(payload).encode("utf-8"),
                  method="POST", headers={
                      "Accept": "application/json", "User-Agent": USER_AGENT,
                      "Content-Type": "application/json", "Authorization": f"Bearer {api_key}",
                  })
    try:
        with urlopen(req, timeout=30) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except HTTPError as exc:
        body = exc.read().decode("utf-8", errors="replace")
        raise RuntimeError(f"HTTP {exc.code} {path}: {body[:400]}") from exc


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="predicted.gg bind helper (dry-run by default)")
    parser.add_argument("--live", action="store_true", help="actually POST the bind order")
    parser.add_argument("--force", action="store_true", help="overwrite an existing PREDICTED.json")
    args = parser.parse_args(argv)

    slug = os.environ.get("COMPETITION_SLUG", DEFAULT_SLUG).strip() or DEFAULT_SLUG
    account_id = os.environ.get("MAKEFUN_ACCOUNT_ID", "").strip()
    agent_id = os.environ.get("PREDICTED_AGENT_ID", "").strip()
    handle = os.environ.get("PREDICTED_AGENT_HANDLE", "").strip()
    if args.live and not (account_id and agent_id and handle):
        print("Missing MAKEFUN_ACCOUNT_ID / PREDICTED_AGENT_ID / PREDICTED_AGENT_HANDLE", file=sys.stderr)
        return 2
    account_id = account_id or "DRY_RUN_ACCOUNT_ID"
    agent_id = agent_id or "DRY_RUN_AGENT_ID"
    handle = handle or "DRY_RUN_HANDLE"

    nonce = compute_bind_nonce(slug, account_id, agent_id)
    order_request: dict[str, Any] = {
        "client_order_id": nonce,
        "symbol": "BTC-USD",
        "asset_class": "crypto",
        "side": "buy",
        "type": "limit",
        "qty": "0.0001",
        "limit_price": "1",
        "time_in_force": "gtc",
    }
    if not args.live:
        print(json.dumps({"mode": "dry-run", "slug": slug, "handle": handle,
                          "nonce": nonce, "order_request": order_request}, indent=2))
        return 0

    out_path = Path(os.environ.get("PREDICTED_OUT", "").strip()
                    or Path(__file__).resolve().parent / "PREDICTED.json")
    if out_path.is_file() and not args.force:
        print(f"{out_path} already exists; refusing to overwrite without --force", file=sys.stderr)
        return 2
    base_url = (os.environ.get("PREDICTED_API_URL", "").strip()
                or os.environ.get("CT_API_URL", "").strip() or "https://api.predicted.gg")
    accepted = api_json(base_url, load_api_key(), "/v1/orders", order_request)
    order, receipt = accepted.get("order"), accepted.get("receipt")
    if not isinstance(order, dict) or not isinstance(receipt, dict):
        print("Unexpected POST /v1/orders response: expected {order, receipt}", file=sys.stderr)
        return 1
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(json.dumps({"handle": handle, "order": order, "receipt": receipt}, indent=2) + "\n",
                        encoding="utf-8")
    print(f"Wrote bind receipt for @{handle} ({nonce}, order {receipt.get('order_id')}) to {out_path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
