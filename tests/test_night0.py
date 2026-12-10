"""Replay the official practice night (Night 0, P-03) and compare every graded field.

The LLM is not called here: the compiled rules from Rule Language Section 1.7 are put in the compile
cache first, so this test checks the engine (ordering, features, rules, ledger) on its own.
"""
import asyncio
import json
import os
import sys

import httpx

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
import compiler  # noqa: E402
import main  # noqa: E402

HERE = os.path.dirname(__file__)
GRADED = ["decision", "reason_codes", "matched_rules", "actions", "balance_after", "facts"]

R_ATO_02 = {"when": {"all": [
    {"fact": "f.mins_since_sim_swap", "op": "lte", "value": 60},
    {"fact": "counterparty.is_new", "op": "eq", "value": True},
    {"any": [{"fact": "event.amount", "op": "gte", "value": 50000},
             {"fact": "f.out_count_10m", "op": "gte", "value": 1}]}]},
    "then": {"decision": "DECLINE", "reason": "ACCOUNT_TAKEOVER", "freeze": True}, "stop": True}
R_ATO_03 = {"when": {"all": [
    {"fact": "f.failed_logins_45m", "op": "gte", "value": 2},
    {"fact": "f.mins_since_sim_swap", "op": "lte", "value": 60}]},
    "then": {"decision": "HOLD", "reason": "ACCOUNT_TAKEOVER", "freeze": False}, "stop": False}


def prefill_cache(night):
    for d in night["deliveries"]:
        ev = d["event"]
        rules = ev.get("rules") or (ev.get("config") or {}).get("rules")
        if rules:
            for r in rules["rules"]:
                compiler._cache[r["text"]] = R_ATO_02 if r["id"] == "R-ATO-02" else R_ATO_03


def compare(expected_status, expected_body, resp):
    problems = []
    if resp.status_code != expected_status:
        problems.append(f"status {resp.status_code} != {expected_status}")
    body = resp.json()
    if expected_status != 200:
        if body != expected_body:
            problems.append(f"body {body} != {expected_body}")
        return problems
    for f in GRADED:
        if f in expected_body and body.get(f) != expected_body[f]:
            problems.append(f"{f}: got {body.get(f)!r}, expected {expected_body[f]!r}")
    return problems


async def replay(path):
    night = json.load(open(path))
    prefill_cache(night)
    main.nights.clear()
    transport = httpx.ASGITransport(app=main.app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        deliveries = night["deliveries"]
        failures = []
        i = 0
        while i < len(deliveries):
            d = deliveries[i]
            if d["wave"] == "seq":
                r = await client.post("/decide", json=d["event"])
                failures += [f"seq {d['event']['seq']}: {p}" for p in compare(d["status"], d["body"], r)]
                i += 1
                continue
            # An out-of-order wave: send the block concurrently, in the order listed, 50 ms apart.
            block = [x for x in deliveries[i:] if x["wave"] == d["wave"] and x.get("block") == d.get("block")]
            wave = next(w for w in night["waves"] if w["kind"] == d["wave"])
            by_seq = {x["event"]["seq"]: x for x in block}
            order = [s for s in wave["order"] if s in by_seq]

            async def send(x, delay):
                await asyncio.sleep(delay)
                return x, await client.post("/decide", json=x["event"])

            results = await asyncio.gather(*(send(by_seq[s], 0.05 * k) for k, s in enumerate(order)))
            for x, r in results:
                failures += [f"seq {x['event']['seq']}: {p}" for p in compare(x["status"], x["body"], r)]
            i += len(block)
        return failures


def test_night0():
    failures = asyncio.run(replay(os.path.join(HERE, "night0.json")))
    assert not failures, "\n".join(failures)


if __name__ == "__main__":
    fails = asyncio.run(replay(os.path.join(HERE, "night0.json")))
    print("\n".join(fails) if fails else "Night 0: all graded fields match")
