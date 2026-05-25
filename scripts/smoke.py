"""Smoke test: import the MCP server, list registered tools, and exercise each
tool path (read + Adjudicator approve + Adjudicator reject).

Run with:  uv run python scripts/smoke.py
"""

from __future__ import annotations

import asyncio
import json
import os
from pathlib import Path

# Force a known POC member so the test is deterministic.
os.environ.setdefault("POC_MEMBER_ID", "M12345")

# Make src importable when running this script from the project root.
import sys

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from src.mcp_server import mcp


def text_of(res):
    """FastMCP's call_tool may return a tuple (blocks, structured) or just blocks."""
    blocks = res[0] if isinstance(res, tuple) else res
    return blocks[0].text if blocks and hasattr(blocks[0], "text") else str(blocks)


async def main() -> None:
    tools = await mcp.list_tools()
    assert len(tools) == 4, f"expected 4 tools, got {len(tools)}"
    print(f"OK — {len(tools)} tools registered:")
    for t in tools:
        print(f"  - {t.name}")

    print()
    print("--- list_accounts ---")
    text = text_of(await mcp.call_tool("list_accounts", {}))
    for a in json.loads(text)["accounts"]:
        print(
            f"  {a['account_id_masked']:>8}  "
            f"{a['account_type']:<14}  {a['nickname']:<22}  ${a['ledger_balance_cad']}"
        )

    print()
    print("--- submit_intent (happy path) ---")
    text = text_of(
        await mcp.call_tool(
            "submit_intent",
            {
                "intent_type": "create_checking_account",
                "account_nickname": "Vacation Fund",
                "initial_deposit_cad": 200.00,
                "source_account_id": "CHQ001",
                "justification": "smoke test",
            },
        )
    )
    payload = json.loads(text)
    assert payload["outcome"] == "executed", payload
    print(f"  executed -> opened {payload['account']['account_id_masked']} ({payload['command_id']})")

    print()
    print("--- submit_intent (rejection) ---")
    text = text_of(
        await mcp.call_tool(
            "submit_intent",
            {
                "intent_type": "create_checking_account",
                "account_nickname": "Mega Fund",
                "initial_deposit_cad": 9999999,
                "source_account_id": "CHQ001",
                "justification": "smoke test rejection",
            },
        )
    )
    payload = json.loads(text)
    assert payload["outcome"] == "rejected", payload
    print(f"  rejected -> {payload['rejection']['rejection_code']}")

    print()
    print("ALL OK")


if __name__ == "__main__":
    asyncio.run(main())
