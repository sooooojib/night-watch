"""The compile path when the LLM is slow, failing or wrong, and the parser's honesty. Fake LLM: no network, no key.

1. SESSION_START / RULES_UPDATE are ACKed within the compile budget even when the LLM is slow or every call fails:
   422 COMPILATION_FAILED is never sent. A rule the LLM answers late (even later than one in-request call may take)
   switches on as soon as the answer arrives, and a later night with the same rule text uses the cache.
2. An LLM answer using a feature window the text does not say ("15 minutes" -> a 60-minute feature) is rejected.
3. With COMPILE_MODE=parser_first nobody double-checks the parser, so it must never be confidently wrong: on the
   80 exam rules (tests/paraphrase_rules*.json, written in the desk's style) every answer it gives is right, and the
   checks in compiler._parse_checked refuse no correct parse of any known rule.
"""
import asyncio
import json
import os
import sys
import time

import httpx

HERE = os.path.dirname(__file__)
sys.path.insert(0, os.path.join(HERE, ".."))
import compiler  # noqa: E402
import main  # noqa: E402
from keywords import BUILTIN_FACTS, EVENT_FIELDS, FEATURES  # noqa: E402
from rule_parser import parse_rule  # noqa: E402

CUST = {"id": "C-1", "segment": "SALARIED", "age_band": "26-35", "account_age_days": 100,
        "last_active_days": 1, "avg_monthly_out": 30000, "home_geo": "Dhaka"}
SLOW_TEXT = "FALLBACK-TEST: a rule only the (fake) LLM understands, slow"
FAIL_TEXT = "FALLBACK-TEST: a rule nobody understands"
HOLD_BIG = {"when": {"fact": "event.amount", "op": "gte", "value": 1000},
            "then": {"decision": "HOLD", "reason": "MULE_ACTIVITY", "freeze": False}, "stop": False}
FAKE_TARGETS = [("fake://llm", "k", "fake-1"), ("fake://llm", "k", "fake-2")]
BUDGET = 0.6


def start(sid, texts):
    rules = [{"id": f"R{i}", "priority": i, "enabled": True, "text": t} for i, t in enumerate(texts)]
    return {"session_id": sid, "seq": 1, "type": "SESSION_START", "ts": "2026-12-10T22:00:00+06:00",
            "received_at": "2026-12-10T22:00:00+06:00",
            "config": {"night_start": "2026-12-10T22:00:00+06:00", "night_end": "2026-12-11T04:00:00+06:00",
                       "hold_capacity_per_hour": 5, "gap_timeout_ms": 1500,
                       "accounts": [{"account_id": "A-1", "customer_id": "C-1", "balance": 100000}],
                       "rules": {"version": "T", "default": {"decision": "APPROVE", "reason": "NONE"},
                                 "rules": rules}}}


def transfer(sid, seq, amount):
    ts = f"2026-12-10T22:10:{seq:02d}+06:00"
    return {"session_id": sid, "seq": seq, "type": "TRANSFER", "ts": ts, "received_at": ts, "customer": CUST,
            "account_id": "A-1", "amount": amount, "rail": "NPSB", "device_id": "D-1", "geo": "Dhaka",
            "counterparty": {"account_id": "X-9", "bank": "B", "name": "N", "first_seen": None}}


def fake_llm(delay, answers, calls):
    """Stands in for compiler._ask_llm: answers every rule it knows after `delay` seconds, else fails."""
    async def ask(rules, target, timeout):
        calls.append([r["id"] for r in rules])
        await asyncio.sleep(delay)
        if not all(r["text"] in answers for r in rules):
            raise ValueError("fake LLM: no valid answer")
        return {r["id"]: answers[r["text"]] for r in rules}
    return ask


def _fast(monkeypatch, background=3.0):
    monkeypatch.setattr(compiler, "TARGETS", FAKE_TARGETS)
    monkeypatch.setattr(compiler, "COMPILE_BUDGET_S", BUDGET)
    monkeypatch.setattr(main, "COMPILE_BUDGET_S", BUDGET)
    monkeypatch.setattr(compiler, "BACKGROUND_S", background)


async def _settle():
    """Let background compiles of this test finish before its event loop closes."""
    bg = [n._bg for n in main.nights.values() if getattr(n, "_bg", None)]
    if bg:
        await asyncio.gather(*bg, return_exceptions=True)


def test_slow_llm_ack_in_budget_then_rule_switches_on(monkeypatch):
    _fast(monkeypatch)
    # The LLM needs longer than one in-request call may take (PER_CALL_S): only a background call, which may
    # take BACKGROUND_PER_CALL_S, can get its answer.
    monkeypatch.setattr(compiler, "PER_CALL_S", 0.5)
    monkeypatch.setattr(compiler, "BACKGROUND_PER_CALL_S", 2.0)
    calls = []
    monkeypatch.setattr(compiler, "_ask_llm", fake_llm(0.9, {SLOW_TEXT: HOLD_BIG}, calls))
    compiler._cache.pop(SLOW_TEXT, None)
    compiler._failures.pop(SLOW_TEXT, None)

    async def run():
        main.nights.clear()
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=main.app), base_url="http://t") as c:
            t = time.perf_counter()
            r = await c.post("/decide", json=start("FB-SLOW", [SLOW_TEXT]))
            assert r.status_code == 200 and r.json()["decision"] == "ACK", r.text  # never 422
            assert time.perf_counter() - t < BUDGET + 0.4, "ACK must come within the compile budget"
            t = time.perf_counter()
            r = await c.post("/decide", json=transfer("FB-SLOW", 2, 5000))  # waits for the background compile
            body = r.json()
            assert body["decision"] == "HOLD" and body["matched_rules"] == ["R0"], body
            assert time.perf_counter() - t < main.REPLY_BY_S, "a payment must not wait past its 8 s"

            n_calls = len(calls)  # a later night with the same text: cached, no LLM call
            r = await c.post("/decide", json=start("FB-SLOW-2", [SLOW_TEXT]))
            assert r.json()["decision"] == "ACK"
            r = await c.post("/decide", json=transfer("FB-SLOW-2", 2, 5000))
            assert r.json()["decision"] == "HOLD" and len(calls) == n_calls
        await _settle()

    asyncio.run(run())


def test_failing_llm_and_unsure_parser_still_ack(monkeypatch):
    _fast(monkeypatch, background=1.0)
    calls = []
    monkeypatch.setattr(compiler, "_ask_llm", fake_llm(0.0, {}, calls))  # every call fails at once
    for t in (FAIL_TEXT, FAIL_TEXT + " 2"):
        compiler._cache.pop(t, None)
        compiler._failures.pop(t, None)

    async def run():
        main.nights.clear()
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=main.app), base_url="http://t") as c:
            t = time.perf_counter()
            r = await c.post("/decide", json=start("FB-FAIL", [FAIL_TEXT]))
            assert r.status_code == 200 and r.json()["decision"] == "ACK", r.text  # never 422
            assert time.perf_counter() - t < BUDGET + 0.4
            r = await c.post("/decide", json=transfer("FB-FAIL", 2, 5000))
            body = r.json()
            assert r.status_code == 200 and body["decision"] == "APPROVE" and body["matched_rules"] == [], body
            upd = {"session_id": "FB-FAIL", "seq": 3, "type": "RULES_UPDATE", "ts": "2026-12-10T22:20:00+06:00",
                   "received_at": "2026-12-10T22:20:00+06:00",
                   "rules": {"version": "T2", "default": {"decision": "APPROVE", "reason": "NONE"},
                             "rules": [{"id": "U1", "priority": 1, "enabled": True, "text": FAIL_TEXT + " 2"}]}}
            r = await c.post("/decide", json=upd)
            assert r.status_code == 200 and r.json()["decision"] == "ACK", r.text
        await _settle()
        assert calls, "the LLM should have been asked"

    asyncio.run(run())


N10 = ("If 5 or more different accounts sent transfers to this payee in the 15 minutes before this event, this "
       "transfer included, decline it as mule activity, freeze the account, and don't check any further rules.")
N10_RIGHT = {"when": {"fact": "f.senders_15m", "op": "gte", "value": 5},
             "then": {"decision": "DECLINE", "reason": "MULE_ACTIVITY", "freeze": True}, "stop": True}
N10_WRONG = dict(N10_RIGHT, when={"fact": "f.senders_to_cp_60m", "op": "gte", "value": 5})


class _FakeResponse:
    def __init__(self, content):
        self.content = content

    def raise_for_status(self):
        pass

    def json(self):
        return {"choices": [{"message": {"content": self.content}}]}


class _FakeClient:
    def __init__(self, answers):
        self.content = json.dumps({"rules": answers})

    async def post(self, *args, **kwargs):
        return _FakeResponse(self.content)


def test_llm_answer_with_unsaid_window_is_rejected(monkeypatch):
    rules = [{"id": "N10", "text": N10}]

    async def ask(answer):
        monkeypatch.setattr(compiler, "_client", _FakeClient([dict(answer, id="N10")]))
        return await compiler._ask_llm(rules, FAKE_TARGETS[0], 1.0)

    assert asyncio.run(ask(N10_RIGHT))["N10"]["when"] == N10_RIGHT["when"]
    try:
        asyncio.run(ask(N10_WRONG))
        raise AssertionError("a 60-minute feature for '15 minutes' must be rejected")
    except ValueError:
        pass


# --- the parser must decline rather than guess ---------------------------------------------------------------
KNOWN = set(EVENT_FIELDS) | set(BUILTIN_FACTS) | set(FEATURES)


def _canon(c):
    """Meaning-preserving normal form: unordered all/any children, single-child groups unwrapped, nested groups
    of the same kind flattened, 'in' with one value is 'eq', every fact outside the keyword table is 'undefined'."""
    if not isinstance(c, dict):
        return c
    for g in ("all", "any"):
        if g in c:
            kids = []
            for k in (_canon(x) for x in c[g]):
                kids.extend(k[g] if isinstance(k, dict) and list(k) == [g] else [k])
            if len(kids) == 1:
                return kids[0]
            return {g: sorted(kids, key=lambda x: json.dumps(x, sort_keys=True, ensure_ascii=False))}
    if "not" in c:
        return {"not": _canon(c["not"])}
    fact, op, value = c.get("fact"), c.get("op"), c.get("value")
    fact = fact if fact in KNOWN else "undefined"
    value = None if op == "is_missing" else value
    if op == "in" and isinstance(value, list) and len(value) == 1:
        op, value = "eq", value[0]
    return {"fact": fact, "op": op, "value": value}


def _canon_rule(r):
    t = r["then"]
    return json.dumps({"when": _canon(r["when"]), "decision": t["decision"], "reason": t["reason"],
                       "freeze": bool(t.get("freeze", False)), "stop": r["stop"]}, sort_keys=True, ensure_ascii=False)


def _exam():
    for name in ("paraphrase_rules.json", "paraphrase_rules2.json"):
        yield from json.load(open(os.path.join(HERE, name), encoding="utf-8"))


def test_parser_is_never_wrong_on_the_exam_rules():
    wrong = []
    for r in _exam():
        got = compiler._parse_checked(r["text"])
        if got is not None and _canon_rule(got) != _canon_rule(r["expect"]):
            wrong.append((r["id"], got["when"]))
    assert not wrong, wrong


def test_checks_refuse_only_wrong_parses():
    texts = []
    night0 = json.load(open(os.path.join(HERE, "night0.json"), encoding="utf-8"))
    for d in night0["deliveries"]:
        ev = d["event"]
        rs = ev["config"]["rules"] if ev["type"] == "SESSION_START" else ev.get("rules")
        texts += [r["text"] for r in (rs or {}).get("rules", [])]
    for name in ("hard_rules.json", "hard_rules2.json"):
        texts += [r["text"] for r in json.load(open(os.path.join(HERE, name), encoding="utf-8"))]
    expect = {r["text"]: r["expect"] for r in _exam()}
    texts += list(expect)
    refused_right = []
    for t in texts:
        p = parse_rule(t)
        if p and compiler.windows_match(p, t) and compiler._parse_checked(t) is None:
            if t not in expect or _canon_rule(p) == _canon_rule(expect[t]):
                refused_right.append(t[:80])  # a correct parse refused (exam answers are checked; others trusted)
    assert not refused_right, refused_right
