"""Unit tests for FiservDNAClient — httpx is mocked, no live network calls.

We assert two things per method:
1. Request shape (URL, headers, body) matches the Postman trial contract.
2. Response flattening turns DNA's payload into the dict shape MockDNAClient
   exposes, so swapping clients is transparent to mcp_server / adjudicator.
"""

from __future__ import annotations

import json
from decimal import Decimal

import httpx
import pytest

from src.fiserv_dna_client import (
    FiservConfig,
    FiservDNAClient,
    _decode_account_id,
    _encode_account_id,
    _flatten_member_profile,
    _flatten_multi_accounts,
    _flatten_transactions,
)


# ── helpers ──────────────────────────────────────────────────────────────────

TOKEN_URL = "https://example.test/fts-apim/oauth2/v2"
HOST_URL = "https://example.test/banking/efx/v1"


def _config(member_party_idents=None) -> FiservConfig:
    return FiservConfig(
        api_key="testkey",
        api_secret="testsecret",
        token_url=TOKEN_URL,
        host_url=HOST_URL,
        org_id="999950001",
        member_party_idents=member_party_idents or {"M12345": "84"},
    )


def _client_with_responses(responses: list[httpx.Response]) -> tuple[FiservDNAClient, list[httpx.Request]]:
    """Stand up a client whose httpx.Client serves a queued list of responses."""
    captured: list[httpx.Request] = []
    queue = list(responses)

    def handler(request: httpx.Request) -> httpx.Response:
        captured.append(request)
        if not queue:
            raise AssertionError(f"no queued response for {request.method} {request.url}")
        return queue.pop(0)

    transport = httpx.MockTransport(handler)
    http = httpx.Client(transport=transport)
    return FiservDNAClient(_config(), http=http), captured


def _token_response() -> httpx.Response:
    return httpx.Response(200, json={"access_token": "abc.def.ghi", "expires_in": "899000", "token_type": "Bearer"})


# ── _encode / _decode round-trip ─────────────────────────────────────────────


def test_encode_decode_account_id_roundtrip():
    assert _decode_account_id(_encode_account_id("DDA", "700019137")) == ("DDA", "700019137")


def test_decode_rejects_unknown_acct_type():
    with pytest.raises(ValueError):
        _decode_account_id("XYZ-12345")


def test_decode_rejects_missing_acct_id():
    with pytest.raises(ValueError):
        _decode_account_id("DDA-")


# ── token cache ──────────────────────────────────────────────────────────────


def test_token_cached_across_calls():
    client, captured = _client_with_responses([
        _token_response(),
        httpx.Response(200, json={"AcctRec": {}}),
        httpx.Response(200, json={"AcctRec": {}}),
    ])
    client.get_account("DDA-1")
    client.get_account("DDA-2")
    # 1 token + 2 calls = 3 requests
    assert len(captured) == 3
    assert str(captured[0].url) == TOKEN_URL
    assert captured[1].headers["Authorization"] == "Bearer abc.def.ghi"
    assert captured[2].headers["Authorization"] == "Bearer abc.def.ghi"


def test_401_triggers_token_refresh_and_retry():
    client, captured = _client_with_responses([
        _token_response(),
        httpx.Response(401, json={"StatusCode": "401"}),
        _token_response(),  # fresh token on retry
        httpx.Response(200, json={"AcctRec": {}}),
    ])
    client.get_account("DDA-1")
    assert len(captured) == 4
    assert str(captured[0].url) == TOKEN_URL
    assert str(captured[2].url) == TOKEN_URL


# ── request shape ────────────────────────────────────────────────────────────


def test_get_member_profile_request_shape():
    client, captured = _client_with_responses([
        _token_response(),
        httpx.Response(200, json={"PartyRec": {"PartyInfo": {"PersonInfo": {"PersonName": {"FirstName": "Jane", "LastName": "Doe"}}}}}),
        httpx.Response(200, json={"AddrRec": []}),
    ])
    client.get_member_profile("M12345")
    party_req = captured[1]
    assert party_req.url.path.endswith("/partyservice/parties/parties/secured")
    assert party_req.headers["Content-Type"] == "application/json"
    efx = json.loads(party_req.headers["EFXHeader"])
    assert efx["OrganizationId"] == "999950001"
    assert efx["Context"] == {"Channel": "WEB", "ClientAppName": "WEB"}
    body = json.loads(party_req.content)
    assert body == {"PartySel": {"PartyKeys": {"PartyIdentType": "MemberNum", "PartyIdent": "84"}}}


def test_list_accounts_request_shape():
    rel = {
        "PartyAcctRelRec": [
            {"PartyAcctRelKeys": {"AcctKeys": {"AcctId": "700019137", "AcctType": "DDA"}}},
            {"PartyAcctRelKeys": {"AcctKeys": {"AcctId": "700046221", "AcctType": "SDA"}}},
        ]
    }
    multi = {
        "MultiAcctRec": [
            {
                "AcctKeys": {"AcctId": "700019137", "AcctType": "DDA"},
                "MultiAcctInfo": {
                    "AcctDtlStatus": "Active",
                    "ProductIdent": "NOW",
                    "Nickname": "Earnmore Checking",
                    "OpenDt": "1955-05-10",
                    "AcctBal": [
                        {"BalType": "Avail", "CurAmt": {"Amt": 5035.27}},
                        {"BalType": "Ledger", "CurAmt": {"Amt": 1350.99}},
                    ],
                },
            }
        ]
    }
    client, captured = _client_with_responses([_token_response(), httpx.Response(200, json=rel), httpx.Response(200, json=multi)])
    accounts = client.list_accounts("M12345")
    rel_body = json.loads(captured[1].content)
    assert rel_body == {"PartyAcctRelSel": {"PartyKeys": {"PartyIdentType": "PersonNum", "PartyIdent": "84"}}}
    multi_body = json.loads(captured[2].content)
    assert multi_body == {"MultiAcctSel": {"AcctKeys": [{"AcctId": "700019137", "AcctType": "DDA"}, {"AcctId": "700046221", "AcctType": "SDA"}]}}
    # Only DDA was returned alive (SDA had no MultiAcctRec entry).
    assert len(accounts) == 1
    a = accounts[0]
    assert a["account_id"] == "DDA-700019137"
    assert a["account_id_masked"] == "***9137"
    assert a["account_type"] == "Chequing"
    assert a["nickname"] == "Earnmore Checking"
    assert a["available_balance_cad"] == "5035.27"
    assert a["ledger_balance_cad"] == "1350.99"
    assert a["member_id"] == "M12345"


def test_get_transactions_routes_by_acct_type():
    client, captured = _client_with_responses([_token_response(), httpx.Response(200, json={"AcctTrnRec": []})])
    client.get_transactions("SDA-700046221", days=14)
    req = captured[1]
    assert req.url.path.endswith("/accttranservice/acctmgmt/acctTrn/secured")
    body = json.loads(req.content)
    assert body["AcctTrnSel"]["AcctKeys"] == {"AcctId": "700046221", "AcctType": "SDA"}
    assert body["RecCtrlIn"]["MaxRecLimit"] == 140  # 14*10, within cap


def test_get_account_returns_none_on_bad_id():
    client, _ = _client_with_responses([_token_response()])  # token will not be requested
    assert client.get_account("not-a-valid-id") is None


def test_create_checking_account_is_not_implemented():
    client, _ = _client_with_responses([_token_response()])
    with pytest.raises(NotImplementedError):
        client.create_checking_account("M12345", "Test", None, None)


# ── flatteners (pure) ────────────────────────────────────────────────────────


def test_flatten_member_profile_pulls_primary_address():
    party = {"PartyRec": {"PartyInfo": {
        "PersonInfo": {
            "PersonName": {"FirstName": "Jane", "MiddleName": "Q", "LastName": "Doe"},
            "ContactPoint": [
                {"Type": "Email", "Value": "jane@example.ca"},
                {"Type": "PhoneMobile", "Value": "+1-416-555-0142"},
            ],
        },
        "OpenDt": "2018-03-15",
        "OriginatingBranchEnumDesc": "Toronto Downtown",
    }}}
    addr = {"AddrRec": [
        {"AddrUse": "ALT", "Addr1": "Old address"},
        {"AddrUse": "PRI", "Addr1": "123 Main St", "City": "Toronto", "StateProv": "ON", "PostalCode": "M5V 2H1", "Country": "CA"},
    ]}
    out = _flatten_member_profile("M12345", "84", party, addr)
    assert out["full_name"] == "Jane Q Doe"
    assert out["email"] == "jane@example.ca"
    assert out["phone"] == "+1-416-555-0142"
    assert out["address"] == {"line1": "123 Main St", "city": "Toronto", "province": "ON", "postal_code": "M5V 2H1", "country": "CA"}
    assert out["branch"] == "Toronto Downtown"
    assert out["member_since"] == "2018-03-15"


def test_flatten_multi_accounts_skips_inactive_and_unknown_types():
    multi = {"MultiAcctRec": [
        {"AcctKeys": {"AcctId": "1", "AcctType": "DDA"}, "MultiAcctInfo": {"AcctDtlStatus": "Closed", "AcctBal": []}},
        {"AcctKeys": {"AcctId": "2", "AcctType": "FOO"}, "MultiAcctInfo": {"AcctDtlStatus": "Active", "AcctBal": []}},
        {"AcctKeys": {"AcctId": "3", "AcctType": "SDA"}, "MultiAcctInfo": {"AcctDtlStatus": "Active", "AcctBal": [{"BalType": "Avail", "CurAmt": {"Amt": 100}}]}},
    ]}
    out = _flatten_multi_accounts("M12345", multi)
    assert [a["account_id"] for a in out] == ["SDA-3"]
    assert out[0]["available_balance_cad"] == "100"


def test_flatten_transactions_classifies_credit_vs_debit():
    resp = {"AcctTrnRec": [
        {"AcctTrnInfo": {"PostDt": "2026-05-20T00:00:00.000", "Desc": "Payroll", "CurAmt": {"Amt": 2500.00}}},
        {"AcctTrnInfo": {"PostDt": "2026-05-18T00:00:00.000", "Desc": "Hydro", "CurAmt": {"Amt": -185.43}}},
    ]}
    out = _flatten_transactions(resp, 30)
    # Compare amounts via Decimal so we don't depend on float→str rounding.
    assert out[0]["date"] == "2026-05-20"
    assert out[0]["description"] == "Payroll"
    assert out[0]["type"] == "credit"
    assert Decimal(out[0]["amount_cad"]) == Decimal("2500.00")
    assert out[1]["type"] == "debit"
    assert Decimal(out[1]["amount_cad"]) == Decimal("185.43")


# ── FiservConfig.from_env reads member mapping ───────────────────────────────


def test_from_env_picks_up_member_party_idents(monkeypatch):
    monkeypatch.setenv("FISERV_API_KEY", "k")
    monkeypatch.setenv("FISERV_API_SECRET", "s")
    monkeypatch.setenv("FISERV_TOKEN_URL", TOKEN_URL)
    monkeypatch.setenv("FISERV_HOST_URL", HOST_URL)
    monkeypatch.setenv("FISERV_ORG_ID", "999950001")
    monkeypatch.setenv("BEEM_M12345_PARTY_IDENT", "84")
    monkeypatch.setenv("BEEM_M99999_PARTY_IDENT", "999")
    cfg = FiservConfig.from_env()
    assert cfg.member_party_idents == {"M12345": "84", "M99999": "999"}


def test_from_env_fails_loud_on_missing(monkeypatch):
    for k in ("FISERV_API_KEY", "FISERV_API_SECRET", "FISERV_TOKEN_URL", "FISERV_HOST_URL"):
        monkeypatch.delenv(k, raising=False)
    with pytest.raises(RuntimeError, match="missing env vars"):
        FiservConfig.from_env()
