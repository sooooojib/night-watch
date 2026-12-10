"""Edge cases: validation, duplicates, gaps, concurrency, hold capacity, verdicts, freeze, internal transfers."""
import asyncio
import os
import sys

import httpx

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
import compiler  # noqa: E402
import main  # noqa: E402

CUST = {"id": "C-1", "segment": "SALARIED", "age_band": "26-35", "account_age_days": 100,
        "last_active_days": 1, "avg_monthly_out": 30000, "home_geo": "Dhaka"}
CUST2 = dict(CUST, id="C-2")

# Rule texts used only in tests; their compiled form is put in the cache (no LLM call).
HOLD_BIG = "TEST: hold transfers of 1000 or more"
DECLINE_FREEZE = "TEST: decline and freeze amounts of 7777"
compiler._cache[HOLD_BIG] = {"when": {"fact": "event.amount", "op": "gte", "value": 1000},
                             "then": {"decision": "HOLD", "reason": "MULE_ACTIVITY", "freeze": False}, "stop": False}
compiler._cache[DECLINE_FREEZE] = {"when": {"fact": "event.amount", "op": "eq", "value": 7777},
                                   "then": {"decision": "DECLINE", "reason": "ACCOUNT_TAKEOVER", "freeze": True},
                                   "stop": True}


def start(sid, rules_texts, balance=100000, cap=2, gap=300):
    rules = [{"id": f"R{i}", "priority": i, "enabled": True, "text": t} for i, t in enumerate(rules_texts)]
    return {"session_id": sid, "seq": 1, "type": "SESSION_START", "ts": "2026-12-10T22:00:00+06:00",
            "received_at": "2026-12-10T22:00:00+06:00",
            "config": {"night_start": "2026-12-10T22:00:00+06:00", "night_end": "2026-12-11T04:00:00+06:00",
                       "hold_capacity_per_hour": cap, "gap_timeout_ms": gap,
                       "accounts": [{"account_id": "A-1", "customer_id": "C-1", "balance": balance},
                                    {"account_id": "A-2", "customer_id": "C-2", "balance": 0}],
                       "rules": {"version": "T", "default": {"decision": "APPROVE", "reason": "NONE"},
                                 "rules": rules}}}


def transfer(sid, seq, amount, minute=10, rail="NPSB", to="X-9"):
    ts = f"2026-12-10T22:{minute:02d}:{seq % 60:02d}+06:00"
    return {"session_id": sid, "seq": seq, "type": "TRANSFER", "ts": ts, "received_at": ts, "customer": CUST,
            "account_id": "A-1", "amount": amount, "rail": rail, "device_id": "D-1", "geo": "Dhaka",
            "counterparty": {"account_id": to, "bank": "B", "name": "N", "first_seen": None}}


def verdict(sid, seq, ref, v, minute=30):
    ts = f"2026-12-10T22:{minute:02d}:00+06:00"
    return {"session_id": sid, "seq": seq, "type": "ANALYST_VERDICT", "ts": ts, "received_at": ts,
            "ref_seq": ref, "verdict": v}


async def run():
    main.nights.clear()
    c = httpx.AsyncClient(transport=httpx.ASGITransport(app=main.app), base_url="http://t")
    ok = []

    def check(name, cond):
        ok.append((name, cond))

    # --- validation
    r = await c.post("/decide", content=b"{not json")
    check("malformed json", (r.status_code, r.json()) == (400, {"error": "MALFORMED_JSON"}))
    r = await c.post("/decide", content=b"[1,2]")
    check("array body", r.json() == {"error": "MALFORMED_JSON"})
    r = await c.post("/decide", json=transfer("nope", 2, 100))
    check("unknown session", r.json() == {"error": "UNKNOWN_SESSION"})
    bad = start("V", []); bad["type"] = "FOO"
    r = await c.post("/decide", json=bad)
    check("unknown type", r.json() == {"error": "UNKNOWN_TYPE"})
    r = await c.post("/decide", json=start("V", []))
    check("start ack", r.json()["decision"] == "ACK")
    e = transfer("V", 2, 100); del e["rail"]
    r = await c.post("/decide", json=e)
    check("missing field", r.json() == {"error": "MISSING_FIELD"})
    e = transfer("V", 2, 100); e["amount"] = 0
    r = await c.post("/decide", json=e)
    check("non-positive amount", r.json() == {"error": "INVALID_FIELD"})
    e = transfer("V", 2, 100); e["amount"] = 10.5
    r = await c.post("/decide", json=e)
    check("float amount", r.json() == {"error": "INVALID_FIELD"})
    e = transfer("V", 2, 100); e["ts"] = "2026-12-10 22:10:00"
    r = await c.post("/decide", json=e)
    check("bad ts", r.json() == {"error": "INVALID_FIELD"})
    e = transfer("V", 2, 100); e["account_id"] = "A-404"
    r = await c.post("/decide", json=e)
    check("unknown account", r.json() == {"error": "UNKNOWN_ACCOUNT"})
    e = transfer("V", 2, 100, rail="INTERNAL", to="A-404")
    r = await c.post("/decide", json=e)
    check("unknown internal payee", r.json() == {"error": "UNKNOWN_ACCOUNT"})
    e = transfer("V", 2, 100); del e["counterparty"]["first_seen"]
    r = await c.post("/decide", json=e)
    check("first_seen key required", r.json() == {"error": "MISSING_FIELD"})

    # --- duplicates
    r1 = await c.post("/decide", json=transfer("V", 2, 100))
    r2 = await c.post("/decide", json=transfer("V", 2, 100))
    check("duplicate same answer", r1.json() == r2.json() and r1.json()["balance_after"] == 99900)
    r = await c.post("/decide", json=transfer("V", 2, 555))
    check("payload mismatch", (r.status_code, r.json()) == (409, {"error": "PAYLOAD_MISMATCH"}))

    # --- gap timeout + stale
    r = await c.post("/decide", json=transfer("V", 4, 100))  # seq 3 never comes; waits 300 ms
    check("gap given up then processed", r.status_code == 200 and r.json()["balance_after"] == 99800)
    r = await c.post("/decide", json=transfer("V", 3, 100))
    check("stale seq", (r.status_code, r.json()) == (409, {"error": "STALE_SEQ"}))

    # --- rush hour: 30 concurrent withdrawals of 10000 from 100000 -> exactly 10 approved
    await c.post("/decide", json=start("R", []))
    rs = await asyncio.gather(*(c.post("/decide", json=transfer("R", s, 10000)) for s in range(31, 1, -1)))
    dec = [x.json()["decision"] for x in rs]
    check("rush: 10 approved, 20 declined", dec.count("APPROVE") == 10 and dec.count("DECLINE") == 20)
    last = max(rs, key=lambda x: 0)  # any
    check("rush: never negative", all(x.json()["balance_after"] >= 0 for x in rs))

    # --- hold capacity (cap 2), verdicts
    await c.post("/decide", json=start("H", [HOLD_BIG], cap=2))
    a = (await c.post("/decide", json=transfer("H", 2, 1000))).json()
    b = (await c.post("/decide", json=transfer("H", 3, 1000))).json()
    d = (await c.post("/decide", json=transfer("H", 4, 1000))).json()
    check("hold 1", a["decision"] == "HOLD" and a["balance_after"] == 99000)
    check("hold 2", b["decision"] == "HOLD" and b["balance_after"] == 98000)
    check("hold capacity exceeded", d["decision"] == "APPROVE" and d["reason_codes"] == ["HOLD_CAPACITY_EXCEEDED"]
          and d["matched_rules"] == ["R0"] and d["balance_after"] == 97000)
    await c.post("/decide", json=verdict("H", 5, 2, "FRAUD"))
    await c.post("/decide", json=verdict("H", 6, 3, "LEGIT"))
    await c.post("/decide", json=verdict("H", 7, 2, "LEGIT"))  # already resolved: no effect
    e = (await c.post("/decide", json=transfer("H", 8, 10, minute=40))).json()
    check("verdicts: fraud released, legit captured", e["balance_after"] == 98000 - 10)

    # --- freeze, then money in still credited, money out declined
    await c.post("/decide", json=start("F", [DECLINE_FREEZE]))
    f1 = (await c.post("/decide", json=transfer("F", 2, 7777))).json()
    check("freeze action", f1["decision"] == "DECLINE" and f1["actions"] == [{"type": "FREEZE", "account_id": "A-1"}])
    sal = {"session_id": "F", "seq": 3, "type": "SALARY_CREDIT", "ts": "2026-12-10T22:20:00+06:00",
           "received_at": "2026-12-10T22:20:00+06:00", "customer": CUST, "account_id": "A-1",
           "amount": 500, "source": "ACME"}
    s = (await c.post("/decide", json=sal)).json()
    check("salary into frozen", s["decision"] == "APPROVE" and s["balance_after"] == 100500)
    f2 = (await c.post("/decide", json=transfer("F", 4, 10, minute=25))).json()
    check("frozen declined", f2["reason_codes"] == ["ACCOUNT_FROZEN"] and f2["matched_rules"] == [])

    # --- insufficient funds, internal transfer credit
    await c.post("/decide", json=start("I", [], balance=500))
    x = (await c.post("/decide", json=transfer("I", 2, 600))).json()
    check("insufficient funds", x["reason_codes"] == ["INSUFFICIENT_FUNDS"] and x["balance_after"] == 500)
    await c.post("/decide", json=transfer("I", 3, 200, rail="INTERNAL", to="A-2"))
    cash = {"session_id": "I", "seq": 4, "type": "MFS_CASHOUT", "ts": "2026-12-10T22:30:00+06:00",
            "received_at": "2026-12-10T22:30:00+06:00", "customer": CUST2, "account_id": "A-2",
            "amount": 200, "agent_id": "AG", "geo": "Dhaka"}
    y = (await c.post("/decide", json=cash)).json()
    check("internal transfer credited receiver", y["decision"] == "APPROVE" and y["balance_after"] == 0)

    await c.aclose()
    return ok


def test_edges():
    results = asyncio.run(run())
    bad = [n for n, good in results if not good]
    assert not bad, bad


if __name__ == "__main__":
    for name, good in asyncio.run(run()):
        print(("PASS " if good else "FAIL ") + name)
