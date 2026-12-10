"""The rule compiler itself, which the other tests skip by pre-filling the compile cache.

1. The hand-written parser must compile every known rule text (Night 0 and tests/hard_rules.json) exactly.
   A fact the keyword table does not define reads as missing, so every such name counts as the same "undefined".
2. Night 0 replayed through the real compile path with no API key (parser fallback), sending the
   out-of-order wave concurrently in the grader's own order (night["waves"]).
"""
import asyncio
import json
import os
import sys

import httpx

HERE = os.path.dirname(__file__)
sys.path.insert(0, os.path.join(HERE, ".."))
import compiler  # noqa: E402
import main  # noqa: E402
from keywords import BUILTIN_FACTS, FEATURES  # noqa: E402
from rule_parser import parse_rule  # noqa: E402

NIGHT0 = json.load(open(os.path.join(HERE, "night0.json"), encoding="utf-8"))
HARD = json.load(open(os.path.join(HERE, "hard_rules.json"), encoding="utf-8"))

# What Rule Language Section 1.7 says the Night 0 rules compile to.
NIGHT0_EXPECTED = {
    "R-ATO-02": {"when": {"all": [
        {"fact": "f.mins_since_sim_swap", "op": "lte", "value": 60},
        {"fact": "counterparty.is_new", "op": "eq", "value": True},
        {"any": [{"fact": "event.amount", "op": "gte", "value": 50000},
                 {"fact": "f.out_count_10m", "op": "gte", "value": 1}]}]},
        "then": {"decision": "DECLINE", "reason": "ACCOUNT_TAKEOVER", "freeze": True}, "stop": True},
    "R-ATO-03": {"when": {"all": [
        {"fact": "f.failed_logins_45m", "op": "gte", "value": 2},
        {"fact": "f.mins_since_sim_swap", "op": "lte", "value": 60}]},
        "then": {"decision": "HOLD", "reason": "ACCOUNT_TAKEOVER", "freeze": False}, "stop": False},
}


def _rulesets(night):
    for d in night["deliveries"]:
        ev = d["event"]
        rs = ev["config"]["rules"] if ev["type"] == "SESSION_START" else ev.get("rules")
        if rs:
            yield rs


def _canon(node):
    """Map every fact the keyword table does not define to 'undefined' (all of them read as missing)."""
    if isinstance(node, dict):
        out = {k: _canon(v) for k, v in node.items()}
        f = node.get("fact")
        if isinstance(f, str) and not (f.startswith("event.") or f in BUILTIN_FACTS or f in FEATURES):
            out["fact"] = "undefined"
        return out
    if isinstance(node, list):
        return [_canon(x) for x in node]
    return node


def test_parser_compiles_every_known_rule():
    cases = [(f"{r['id']}@{rs['version']}", r["text"], NIGHT0_EXPECTED[r["id"]])
             for rs in _rulesets(NIGHT0) for r in rs["rules"]]
    cases += [(h["id"], h["text"], h["expect"]) for h in HARD]
    wrong = []
    for name, text, want in cases:
        got = parse_rule(text)
        if got is None or _canon(got) != _canon(want):
            wrong.append((name, got))
    assert not wrong, wrong


async def _replay_uncached():
    main.nights.clear()
    for rs in _rulesets(NIGHT0):  # other tests pre-fill these; force a real compile
        for r in rs["rules"]:
            compiler._cache.pop(r["text"], None)

    c = httpx.AsyncClient(transport=httpx.ASGITransport(app=main.app), base_url="http://t")
    by_seq = {d["event"]["seq"]: d for d in NIGHT0["deliveries"]}
    ooo_orders = [w["order"] for w in NIGHT0["waves"] if w["kind"] == "ooo"]
    ooo_seqs = {s for order in ooo_orders for s in order}
    diffs = []

    async def send(seq, delay=0.0):
        await asyncio.sleep(delay)
        d = by_seq[seq]
        r = await c.post("/decide", json=d["event"])
        body = r.json()
        bad = [k for k in d["body"] if k != "explanation" and body.get(k) != d["body"][k]]
        if r.status_code != d["status"] or bad:
            diffs.append((seq, r.status_code, bad, body))

    done = set()
    for seq in sorted(by_seq):
        if seq in done:
            continue
        order = next((o for o in ooo_orders if seq in o), None)
        if order:  # whole wave at once, staggered under 100 ms, in the grader's order
            await asyncio.gather(*(send(s, 0.03 * i) for i, s in enumerate(order)))
            done.update(order)
        else:
            await send(seq)
            done.add(seq)
    await c.aclose()
    return diffs, ooo_seqs


def test_night0_through_real_compiler_without_api_key():
    saved = compiler.API_KEY, compiler.TARGETS
    compiler.API_KEY, compiler.TARGETS = "", []  # no LLM: the parser fallback must carry the night
    try:
        diffs, ooo_seqs = asyncio.run(_replay_uncached())
    finally:
        compiler.API_KEY, compiler.TARGETS = saved
    assert ooo_seqs, "Night 0 should contain an out-of-order wave"
    assert not diffs, diffs
