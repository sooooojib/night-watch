"""Smoke test against the DEPLOYED service. Skipped unless NW_LIVE_URL is set:

    NW_LIVE_URL=https://jnu-night-watch.onrender.com python -m pytest tests/test_live.py -q

Replays Night 0 under a fresh session id (so it never collides with an earlier run), then checks a
duplicate replays the stored answer and a changed payload gets 409 PAYLOAD_MISMATCH.
"""
import json
import os
import time

import httpx
import pytest

LIVE = os.environ.get("NW_LIVE_URL", "").rstrip("/")
HERE = os.path.dirname(__file__)

pytestmark = pytest.mark.skipif(not LIVE, reason="set NW_LIVE_URL to test the deployed service")


def test_live_night0():
    night = json.load(open(os.path.join(HERE, "night0.json"), encoding="utf-8"))
    sid = f"S-LIVE-{int(time.time())}"
    with httpx.Client(base_url=LIVE, timeout=90) as c:
        h = c.get("/health")
        assert (h.status_code, h.json()) == (200, {"status": "ok"})

        diffs, slow = [], []
        for d in night["deliveries"]:
            ev = dict(d["event"], session_id=sid)
            t = time.perf_counter()
            r = c.post("/decide", json=ev, timeout=8)
            if time.perf_counter() - t > 2:
                slow.append(ev["seq"])
            bad = [k for k in d["body"] if k != "explanation" and r.json().get(k) != d["body"][k]]
            if r.status_code != d["status"] or bad:
                diffs.append((ev["seq"], r.status_code, bad))
        assert not diffs, diffs
        assert not slow, f"seqs slower than 2 s: {slow}"

        transfer = next(dict(d["event"], session_id=sid) for d in night["deliveries"]
                        if d["event"]["type"] == "TRANSFER")
        expected = next(d["body"] for d in night["deliveries"] if d["event"]["type"] == "TRANSFER")
        r = c.post("/decide", json=transfer)
        assert r.status_code == 200 and r.json()["decision"] == expected["decision"]
        r = c.post("/decide", json=dict(transfer, amount=transfer["amount"] + 1))
        assert (r.status_code, r.json()) == (409, {"error": "PAYLOAD_MISMATCH"})
