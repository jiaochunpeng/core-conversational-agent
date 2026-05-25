"""One-shot probe of the Fiserv Banking Hub trial credentials.

Goal: prove that the API key + secret from `API Key - BHTRIALAPP.txt` can
(a) exchange for an OAuth2 access token at the cert/non-prod token URL,
and (b) successfully call one read-only endpoint (`Get Party By Member
Num Org`). No writes. Run before building the real DNA gateway client.

Credentials are read from environment variables (see `.env.example`).
Optionally, point `FISERV_CREDS_FILE` at the trial txt file to auto-load.

Run:
    uv run python scripts/probe_fiserv.py
"""

from __future__ import annotations

import base64
import json
import os
import re
import sys
import uuid
from pathlib import Path
from typing import Any

import httpx


CRED_KEYS = ("FISERV_API_KEY", "FISERV_API_SECRET", "FISERV_TOKEN_URL", "FISERV_HOST_URL")


def _load_dotenv(path: Path) -> None:
    """Tiny .env loader (no python-dotenv dep). Does not overwrite existing env."""
    if not path.exists():
        return
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        k = k.strip()
        v = v.strip().strip('"').strip("'")
        if k and v and k not in os.environ:
            os.environ[k] = v


def _load_creds_file(path: Path) -> None:
    """Extract creds from the BHTRIALAPP trial txt. Skipped if any env var is already set."""
    if not path.exists() or all(os.environ.get(k) for k in CRED_KEYS):
        return
    text = path.read_text(encoding="utf-8")
    patterns = {
        "FISERV_API_KEY": r"API key\s*-\s*(\S+)",
        "FISERV_API_SECRET": r"API secret\s*-\s*(\S+)",
        "FISERV_HOST_URL": r"Host URL\s*-\s*(\S+)",
        "FISERV_TOKEN_URL": r"Token URL\s*-\s*(\S+)",
    }
    for env_key, pat in patterns.items():
        m = re.search(pat, text)
        if m and not os.environ.get(env_key):
            os.environ[env_key] = m.group(1)


def _decode_jwt_payload(token: str) -> dict[str, Any]:
    """Best-effort JWT payload decode (no signature check — diagnostics only)."""
    try:
        payload_b64 = token.split(".")[1]
        # base64url padding
        payload_b64 += "=" * (-len(payload_b64) % 4)
        return json.loads(base64.urlsafe_b64decode(payload_b64))
    except Exception:  # noqa: BLE001
        return {}


def _redact(s: str | None, keep: int = 6) -> str:
    if not s:
        return "<missing>"
    if len(s) <= keep * 2:
        return "***"
    return f"{s[:keep]}…{s[-keep:]} ({len(s)} chars)"


def step(label: str) -> None:
    print(f"\n=== {label} ===", flush=True)


def main() -> int:
    project_root = Path(__file__).resolve().parent.parent
    _load_dotenv(project_root / ".env")
    creds_file = Path(os.environ.get("FISERV_CREDS_FILE", project_root / "reference" / "API Key - BHTRIALAPP.txt"))
    _load_creds_file(creds_file)

    api_key = os.environ.get("FISERV_API_KEY")
    api_secret = os.environ.get("FISERV_API_SECRET")
    token_url = os.environ.get("FISERV_TOKEN_URL")
    host_url = os.environ.get("FISERV_HOST_URL")
    org_id = os.environ.get("FISERV_ORG_ID", "999950001")
    party_ident = os.environ.get("FISERV_PROBE_PARTY_IDENT", "1131")

    step("Inputs")
    print(f"  token_url  : {token_url}")
    print(f"  host_url   : {host_url}")
    print(f"  org_id     : {org_id}")
    print(f"  api_key    : {_redact(api_key)}")
    print(f"  api_secret : {_redact(api_secret)}")
    print(f"  party_ident: {party_ident}  (Postman trial test data)")

    missing = [k for k, v in {
        "FISERV_API_KEY": api_key,
        "FISERV_API_SECRET": api_secret,
        "FISERV_TOKEN_URL": token_url,
        "FISERV_HOST_URL": host_url,
    }.items() if not v]
    if missing:
        print(f"\nERROR: missing required env vars: {', '.join(missing)}", file=sys.stderr)
        print("Set them in .env, export them, or point FISERV_CREDS_FILE at the trial txt.", file=sys.stderr)
        return 2

    timeout = httpx.Timeout(connect=10.0, read=30.0, write=15.0, pool=10.0)
    with httpx.Client(timeout=timeout) as client:
        # ── Step 1: OAuth2 client_credentials grant ────────────────────────
        step("Step 1: OAuth2 token exchange")
        try:
            r = client.post(
                token_url,  # type: ignore[arg-type]
                auth=(api_key, api_secret),  # type: ignore[arg-type]
                headers={"Content-Type": "application/x-www-form-urlencoded"},
                data={"grant_type": "client_credentials"},
            )
        except httpx.HTTPError as exc:
            print(f"FAIL: token request raised {type(exc).__name__}: {exc}", file=sys.stderr)
            return 3

        print(f"  HTTP {r.status_code}  ({r.elapsed.total_seconds():.2f}s)")
        if r.status_code != 200:
            print(f"FAIL: token response body (first 500 chars):\n  {r.text[:500]}", file=sys.stderr)
            return 4
        token_resp = r.json()
        access_token = token_resp.get("access_token")
        if not access_token:
            print(f"FAIL: no access_token in response: {token_resp}", file=sys.stderr)
            return 5
        print(f"  token      : {_redact(access_token)}")
        print(f"  token_type : {token_resp.get('token_type')}")
        print(f"  expires_in : {token_resp.get('expires_in')}")
        claims = _decode_jwt_payload(access_token)
        if claims:
            print(f"  appName    : {claims.get('applicationName')}")
            print(f"  vendorId   : {claims.get('vendorId')}")
            print(f"  appId      : {claims.get('applicationId')}")
            print(f"  channel    : {claims.get('channel')}")

        # ── Step 2: Read-only call — Get Party By Member Num Org ───────────
        step(f"Step 2: Get Party By Member Num Org (OrgId={org_id}, PartyIdent={party_ident})")
        efx_header = json.dumps({
            "OrganizationId": org_id,
            "TrnId": str(uuid.uuid4()),
            "Context": {"Channel": "WEB", "ClientAppName": "WEB"},
        })
        url = f"{host_url.rstrip('/')}/partyservice/parties/parties/secured"
        body = {"PartySel": {"PartyKeys": {"PartyIdentType": "MemberNum", "PartyIdent": party_ident}}}
        try:
            r = client.post(
                url,
                headers={
                    "Authorization": f"Bearer {access_token}",
                    "Content-Type": "application/json",
                    "EFXHeader": efx_header,
                },
                json=body,
            )
        except httpx.HTTPError as exc:
            print(f"FAIL: party request raised {type(exc).__name__}: {exc}", file=sys.stderr)
            return 6

        print(f"  HTTP {r.status_code}  ({r.elapsed.total_seconds():.2f}s)")
        if r.status_code != 200:
            print(f"  body (first 800): {r.text[:800]}")
            print("FAIL: non-200 from party service", file=sys.stderr)
            return 7

        data = r.json()
        print(f"  top keys   : {list(data.keys())}")
        status = data.get("Status", {})
        if status:
            print(f"  Status     : {status.get('StatusCode')} {status.get('StatusDesc')} ({status.get('SvcProviderName')})")
        # dump response for inspection (gitignored under scratch/)
        scratch = project_root / "scratch"
        scratch.mkdir(exist_ok=True)
        out = scratch / "probe_party_response.json"
        out.write_text(json.dumps(data, indent=2), encoding="utf-8")
        print(f"  full body  : wrote {out.relative_to(project_root)} ({len(r.content)} bytes)")
        # heuristic readback for whatever shape DNA returned
        preview = json.dumps(data, indent=2)
        if len(preview) > 1200:
            preview = preview[:1200] + "\n  …(truncated, see file)"
        print(f"  preview    :\n{preview}")

    step("Result")
    print("PASS — token exchange + read-only DNA call succeeded.")
    print("Ready to build src/fiserv_dna_client.py against the same flow.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
