"""Replay Night 0 (including its out-of-order wave) against a deployed URL. Usage: python tests/live_check.py URL"""
import asyncio
import json
import os
import sys
import time

import httpx

URL = sys.argv[1] if len(sys.argv) > 1 else "https://jnu-night-watch.onrender.com"
night = json.load(open(os.path.join(os.path.dirname(__file__), "night0.json")))


async def main():
    sid = f"LIVE-{int(time.time())}"
    async with httpx.AsyncClient(base_url=URL, timeout=30) as c:
        print("health:", (await c.get("/health")).json())
        ds = night["deliveries"]
        i = 0
        while i < len(ds):
            group = [ds[i]]
            if ds[i]["wave"] != "seq":
                group = [x for x in ds if x["wave"] == ds[i]["wave"] and x.get("block") == ds[i].get("block")]
                order = next(w for w in night["waves"] if w["kind"] == ds[i]["wave"])["order"]
                group.sort(key=lambda x: order.index(x["event"]["seq"]))

            async def send(d, delay):
                await asyncio.sleep(delay)
                ev = dict(d["event"], session_id=sid)
                t = time.time()
                r = await c.post("/decide", json=ev)
                return d, r, time.time() - t

            for d, r, dt in await asyncio.gather(*(send(d, 0.05 * k) for k, d in enumerate(group))):
                b = r.json()
                ok = r.status_code == d["status"] and all(b.get(k) == v for k, v in d["body"].items() if k != "explanation")
                print(d["event"]["seq"], d["event"]["type"], r.status_code, f"{dt:.2f}s", "OK" if ok else f"MISMATCH {b}")
            i += len(group)


asyncio.run(main())
