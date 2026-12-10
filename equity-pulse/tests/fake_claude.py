"""Stand-in for `claude -p` used by the driver tests (EP_CLAUDE_CMD). Makes no LLM call of any kind.

Reads the prompt from stdin, prints one JSON envelope like `claude -p --output-format json`.
FAKE_CLAUDE_MODE: cards (default) | badref | prose | reject | fail | nonjson
FAKE_CLAUDE_LOG: when set, a folder that gets one file per invocation (an independent call counter), holding the
argv and the prompt it was sent. FAKE_CLAUDE_FAIL_TICKER: an analyst call about that ticker fails.
FAKE_CLAUDE_ANALYST_CARDS=1: analysts return evidence plus a card. FAKE_CLAUDE_CRITIC_FAIL=1: every critic call fails.
"""

import json
import os
import sys
import time
import uuid


def _candidates(text: str) -> list[dict]:
    marker = text.rfind("# candidates JSON")
    start = text.find("```json", marker) + len("```json")
    end = text.find("```", start)
    payload = json.loads(text[start:end])
    items: list[dict] = []
    for key in ("bucket_1", "bucket_2", "bucket_3"):
        items.extend(payload.get("buckets", {}).get(key, []))
    return items


def _card(c: dict, ref_scale: float = 1.0, levels_scale: float = 1.0) -> str:
    if levels_scale != 1.0:  # model-invented stop/target with the ref price kept
        c = dict(c, stop_price=c["stop_price"] * (2 - levels_scale), target_price=c["target_price"] * levels_scale)
    direction = c["direction"]
    tail = (
        "- **How this fails (Invalidation)**: Break below the stop."
        if direction == "LONG"
        else "- **Squeeze / Upside Hazard**: Watch float and short volume."
    )
    horizon = {1: "1-5d", 2: "2-8w", 3: "1-6m+"}[int(c["bucket"])]
    return (
        f"### [{direction}] {c['ticker']} — Bucket {c['bucket']} ({horizon})\n"
        f"- **Plain-English Takeaway**: {c['ticker']} is flagged by the screen.\n"
        f"- **Ref Price**: ${c['ref_price'] * ref_scale:.2f} | **RVOL**: {c['rvol_20d']:.2f}x | **Market Cap**: ${c['market_cap']:,.0f}\n"
        f"- **Entry Zone**: ${c['entry_low']:.2f} - ${c['entry_high']:.2f} | **Stop Price**: ${c['stop_price']:.2f} | "
        f"**Target Price**: ${c['target_price']:.2f} (R:R {c['reward_risk_ratio']:.2f})\n"
        f"- **Deterministic Drivers**: {'; '.join(c.get('reasons', []))}\n"
        f"{tail}\n\n"
    )


def main() -> int:
    text = sys.stdin.read()
    mode = os.environ.get("FAKE_CLAUDE_MODE", "cards")
    log = os.environ.get("FAKE_CLAUDE_LOG")
    if log:
        # One file per call: the two specialists run in parallel, and a shared append on Windows can lose a line.
        os.makedirs(log, exist_ok=True)
        with open(os.path.join(log, f"{os.getpid()}-{uuid.uuid4().hex}.call"), "x", encoding="utf-8") as fh:
            fh.write(json.dumps({"argv": sys.argv[1:], "critic": "Risk Critic" in text, "stdin": text}) + "\n")
    fail_ticker = os.environ.get("FAKE_CLAUDE_FAIL_TICKER")
    if fail_ticker and "Risk Critic" not in text and f'"ticker": "{fail_ticker}"' in text:
        print(f"fake analyst failing on purpose for {fail_ticker}", file=sys.stderr)
        return 1
    if mode == "fail":
        print("fake claude failing on purpose", file=sys.stderr)
        return 1
    if mode == "errorcost":
        # a call that fails with a turn limit but still reports what it cost
        print(json.dumps({"is_error": True, "subtype": "error_max_turns", "result": "", "total_cost_usd": 0.2}))
        return 1
    if mode == "nonjson":
        print("this is not an envelope")
        return 0
    is_critic = "Risk Critic" in text
    if mode == "hang_critic" and is_critic:
        time.sleep(600)  # a hung critic: only the driver's timeout ends it
    if is_critic and os.environ.get("FAKE_CLAUDE_CRITIC_FAIL") == "1":
        print("fake critic failing on purpose", file=sys.stderr)
        return 1
    if not is_critic and os.environ.get("FAKE_CLAUDE_ANALYST_CARDS") == "1" and "# candidates JSON" in text:
        c = _candidates(text)[0]
        result = f"#### Evidence — {c['ticker']}\n- Fake evidence.\n\n" + _card(c)
    elif not is_critic:
        result = "Specialist notes (fake)."
    else:
        items = _candidates(text)
        longs = [c for c in items if c["direction"] == "LONG"][:2]
        shorts = [c for c in items if c["direction"] == "SHORT"][:1]
        picks = (longs + shorts)[:2] or items[:2]
        head = "# Equity Pulse Daily Research Brief — fake\n\n## Plain-English Summary\nFake brief for tests.\n\n"
        if mode == "prose":
            result = head + "Everything looks fine today, nothing specific to report.\n"
        elif mode == "reject":
            result = head + "No setups passed review today.\n"
        else:
            cards = "".join(_card(c, 1.05 if (mode == "badref" and i == 0) else 1.0,
                                  1.10 if (mode == "badlevels" and i == 0) else 1.0) for i, c in enumerate(picks))
            result = head + "## Investing Recommendations (Long)\n\n" + cards
    usage = json.loads(os.environ.get("FAKE_CLAUDE_USAGE") or '{"claude-sonnet-fake-1": {"outputTokens": 120}}')
    cost = float(os.environ.get("FAKE_CLAUDE_COST") or 0.01)
    print(json.dumps({"result": result, "total_cost_usd": cost, "modelUsage": usage}))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
