"""Exam: compile NEW rule wordings (tests/paraphrase_rules.json, written in the desk's style of Rule Language
Section 1.7) and compare with the correct compiled rule. Not collected by pytest; run it by hand:

    python tests/paraphrase_exam.py          # hand-written parser only
    python tests/paraphrase_exam.py --llm    # parser + LLM (needs GEMINI_API_KEY / LLM_API_KEY in the
                                             # environment, in ./.env or in ../.env)

Rules are compared by meaning-preserving normal form: children of all/any are unordered, a group with one child is
that child, nested groups of the same kind are flattened, "in" with one element is "eq", is_missing ignores its
value, and every fact the keyword table does not define is the same "undefined" (they all read as missing).
"""
import asyncio
import json
import os
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, ROOT)


def _load_env():
    for path in (os.path.join(ROOT, ".env"), os.path.join(os.path.dirname(ROOT), ".env")):
        if os.path.exists(path):
            for line in open(path, encoding="utf-8-sig"):
                line = line.strip()
                if line and not line.startswith("#") and "=" in line:
                    k, v = line.split("=", 1)
                    os.environ.setdefault(k.strip(), v.strip().strip('"').strip("'"))


_load_env()
import compiler  # noqa: E402  (reads the API key at import)
from keywords import BUILTIN_FACTS, EVENT_FIELDS, FEATURES  # noqa: E402
parse_safe = getattr(compiler, "parse_safe", None) or compiler._parse_checked  # the parser exactly as the server uses it

EVENT_SET = set(EVENT_FIELDS)


def known(fact):
    return isinstance(fact, str) and (fact in EVENT_SET or fact in BUILTIN_FACTS or fact in FEATURES)


def canon(c):
    if not isinstance(c, dict):
        return c
    for g in ("all", "any"):
        if g in c:
            kids = []
            for k in c[g]:
                k = canon(k)
                if isinstance(k, dict) and list(k) == [g]:
                    kids.extend(k[g])
                else:
                    kids.append(k)
            if len(kids) == 1:
                return kids[0]
            return {g: sorted(kids, key=lambda x: json.dumps(x, sort_keys=True, ensure_ascii=False))}
    if "not" in c:
        return {"not": canon(c["not"])}
    fact, op, value = c.get("fact"), c.get("op"), c.get("value")
    if not known(fact):
        fact = "undefined"
    if op == "is_missing":
        value = None
    if op == "in" and isinstance(value, list) and len(value) == 1:
        op, value = "eq", value[0]
    return {"fact": fact, "op": op, "value": value}


def canon_rule(r):
    then = r.get("then") or {}
    return {"when": canon(r.get("when")), "then": {"decision": then.get("decision"), "reason": then.get("reason"),
                                                   "freeze": bool(then.get("freeze", False))}, "stop": r.get("stop")}


def unlisted_event_paths(c, out):
    """event.<path> facts that are NOT keywords: the engine would read an unlisted event field instead of missing."""
    if isinstance(c, dict):
        for g in ("all", "any"):
            for k in c.get(g, []):
                unlisted_event_paths(k, out)
        if "not" in c:
            unlisted_event_paths(c["not"], out)
        f = c.get("fact")
        if isinstance(f, str) and f.startswith("event.") and f not in EVENT_SET:
            out.append(f)
    return out


def dump(x):
    return json.dumps(x, sort_keys=True, ensure_ascii=False)


def grade(got, want):
    if got is None:
        return "NONE", ""
    g, w = canon_rule(got), canon_rule(want)
    warn = unlisted_event_paths(got.get("when"), [])
    status = "OK" if dump(g) == dump(w) else "WRONG"
    detail = "" if status == "OK" else f"\n      got : {dump(g)}\n      want: {dump(w)}"
    if warn:
        detail += f"\n      warning: unlisted event fields {warn} (engine reads them instead of 'missing')"
    return status, detail


async def llm_compile(rules, pause=1.0):
    """Compile with the LLM like the server does (chunks of compiler.CHUNK), asking each target in turn for the
    rules still missing (an answer may cover only some of them)."""
    out, meta = {}, {}
    for i in range(0, len(rules), compiler.CHUNK):
        part = [{"id": r["id"], "text": r["text"]} for r in rules[i:i + compiler.CHUNK]]
        for attempt in range(len(compiler.TARGETS) * 2):
            todo = [r for r in part if r["id"] not in out]
            if not todo:
                break
            target = compiler.TARGETS[attempt % len(compiler.TARGETS)]
            t = time.perf_counter()
            try:
                got = await compiler._ask_llm(todo, target, 20)
                el = time.perf_counter() - t
                for rid, c in got.items():
                    out[rid], meta[rid] = c, f"{target[2]} {el:.1f}s"
            except Exception as e:  # rate limit / bad output -> next model
                print(f"   [{todo[0]['id']}..] {target[2]}: {type(e).__name__} {str(e)[:90]}", flush=True)
                await asyncio.sleep(pause)
        await asyncio.sleep(pause)
    return out, meta


def main():
    use_llm = "--llm" in sys.argv
    name = next((a for a in sys.argv[1:] if a.endswith(".json")), "paraphrase_rules.json")
    rules = json.load(open(os.path.join(HERE, os.path.basename(name)), encoding="utf-8"))
    llm, meta = ({}, {})
    if use_llm:
        if not compiler.TARGETS:
            sys.exit("No GEMINI_API_KEY / LLM_API_KEY found (environment, ./.env or ../.env).")
        llm, meta = asyncio.run(llm_compile(rules))

    tally = {"parser": {}, "llm": {}}
    for r in rules:
        p_status, p_detail = grade(parse_safe(r["text"]), r["expect"])
        tally["parser"][p_status] = tally["parser"].get(p_status, 0) + 1
        line = f"{r['id']}  parser {p_status:<5}"
        detail = p_detail
        if use_llm:
            l_status, l_detail = grade(llm.get(r["id"]), r["expect"])
            tally["llm"][l_status] = tally["llm"].get(l_status, 0) + 1
            line += f"  llm {l_status:<5} {meta.get(r['id'], '')}"
            if l_detail:
                detail += ("\n    LLM:" + l_detail)
        print(line + (("\n    parser:" + p_detail) if p_detail and not use_llm else (detail and "\n    " + detail.strip())))
    print("\nTOTAL", len(rules), "| parser", tally["parser"], "| llm", tally["llm"] if use_llm else "(not run)")


if __name__ == "__main__":
    main()
