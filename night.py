"""One simulated night: ledger, history, decision pipeline (Problem Statement Section 10)."""
import asyncio

from compiler import compile_ruleset, finish_ruleset
from features import compute_builtin, compute_feature, get_path
from keywords import BUILTIN_FACTS, ECHO_FACTS, EVENT_FIELDS, FEATURES, IN_TYPES, OUT_TYPES

EVENT_FACTS = set(EVENT_FIELDS)
from rules import facts_read, run_rules
from validation import parse_ts

ACK = {"decision": "ACK", "reason_codes": ["NONE"], "matched_rules": [], "actions": []}


def with_stand_ins(compiled, missing, rules, previous):
    """While a new rule is still compiling, keep the previous ruleset's rule with the same id in its
    place (the desk usually restates a rule under the same id), so the night never loses a working rule.
    The complete new ruleset replaces this as soon as the background compile finishes."""
    old = {r["id"]: r for r in previous.get("rules", [])}
    # A stand-in may differ from the new rule, and a freeze can't be undone, so stand-ins never freeze.
    stand_ins = [dict(old[i], then=dict(old[i]["then"], freeze=False)) for i in missing if i in old]
    if not stand_ins:
        return compiled
    prio = {r["id"]: (r["priority"], r["id"]) for r in rules.get("rules", [])}
    merged = sorted(compiled["rules"] + stand_ins, key=lambda r: prio.get(r["id"], (0, r["id"])))
    return {"default": compiled["default"], "rules": merged}


class Night:
    def __init__(self, session_id, config):
        self.session_id = session_id
        self.config = config
        self.hold_cap = config["hold_capacity_per_hour"]
        self.gap_ms = config["gap_timeout_ms"]
        self.balances = {a["account_id"]: a["balance"] for a in config["accounts"]}
        self.frozen = set()
        self.holds = {}          # seq -> {"account", "amount", "to", "open"}
        self.holds_per_hour = {}  # "YYYY-MM-DDTHH" -> final HOLDs used
        self.fraud_payees = set()
        self.history = []        # (ts_epoch, event) of every processed event, seq order
        self.by_seq = {}         # seq -> processed event
        # No rules until SESSION_START compiles: every event gets the default.
        self.ruleset = {"default": config["rules"].get("default", {"decision": "APPROVE", "reason": "NONE"}),
                        "rules": []}

        self.rules_gen = 0       # bumped by every ruleset, so a late background compile can't revive an old one
        self._bg = None

        # Ordering state (used by main.py)
        self.next_seq = 1
        self.done = {}      # seq -> (payload_key, status, body)
        self.pending = {}   # seq -> (event, payload_key, future)
        self.busy = False
        self.timer = None
        self.timer_seq = None

    # ------------------------------------------------------------------
    async def process(self, ev, budget=None):
        """Process one valid, new event in its turn. Returns (status, body).
        budget: seconds left for compiling (the 8 s limit counts from when the request arrived)."""
        etype = ev["type"]
        t = parse_ts(ev["ts"])
        try:
            if etype in ("SESSION_START", "RULES_UPDATE"):
                rules = ev["config"]["rules"] if etype == "SESSION_START" else ev["rules"]
                # The expected answer is always ACK (Rule Language 1.8), so we never send 422: we use
                # every rule that compiled in time and finish the rest in the background.
                self.rules_gen += 1
                self._bg = None  # an older ruleset's background compile is obsolete: payments must not wait on it
                compiled, missing = await compile_ruleset(rules, budget)
                self.ruleset = with_stand_ins(compiled, missing, rules, self.ruleset)
                if missing:
                    print(f"[{self.session_id}] seq {ev['seq']} not compiled yet: {missing}", flush=True)
                    self._bg = asyncio.ensure_future(self._finish_rules(rules, self.rules_gen))
                return 200, dict(ACK)
            if etype == "ANALYST_VERDICT":
                self._verdict(ev)
                return 200, dict(ACK)
            if etype in IN_TYPES:
                return 200, self._money_in(ev)
            if etype in OUT_TYPES:
                return 200, self._money_out(ev, t)
            return 200, dict(ACK)  # LOGIN, SIM_SWAP, DEVICE_CHANGE, ... and SESSION_END
        finally:
            self.history.append((t, ev))
            self.by_seq[ev["seq"]] = ev

    async def _finish_rules(self, rules, gen):
        """Background: switch on the rest of the ruleset as soon as it compiles (if still the live one)."""
        full = await finish_ruleset(rules)
        if full is not None and self.rules_gen == gen:
            self.ruleset = full
            print(f"[{self.session_id}] ruleset completed in the background", flush=True)

    # ------------------------------------------------------------------
    def _money_in(self, ev):
        acc = ev["account_id"]
        self.balances[acc] += ev["amount"]
        return {"decision": "APPROVE", "reason_codes": ["NONE"], "matched_rules": [], "actions": [],
                "balance_after": self.balances[acc], "facts": {},
                "explanation": f"Money in: {ev['amount']} Taka credited to {acc}."}

    def _money_out(self, ev, t):
        acc = ev["account_id"]
        amount = ev["amount"]

        def system(code, why):
            return {"decision": "DECLINE", "reason_codes": [code], "matched_rules": [], "actions": [],
                    "balance_after": self.balances[acc], "facts": {}, "explanation": why}

        # Step 2: frozen account
        if acc in self.frozen:
            return system("ACCOUNT_FROZEN", f"Declined: account {acc} is frozen.")
        # Step 3: funds
        if self.balances[acc] < amount:
            return system("INSUFFICIENT_FUNDS",
                          f"Declined: available balance {self.balances[acc]} is less than {amount}.")

        # Step 4: rule engine
        cache = {}

        def get_fact(name):
            if name in cache:
                return cache[name]
            if not isinstance(name, str):
                v = None
            elif name in EVENT_FACTS:  # undocumented event fields count as missing
                v = get_path(ev, name[len("event."):])
            elif name in FEATURES:
                v = compute_feature(name, ev, t, self.history)
            elif name in BUILTIN_FACTS:
                v = compute_builtin(name, ev, t, self)
            else:
                v = None  # not in the keyword table -> missing
            cache[name] = v
            return v

        decision, reasons, matched, freeze = run_rules(self.ruleset, get_fact)

        facts = {}
        for rule in self.ruleset["rules"]:
            for name in facts_read(rule["when"], []):
                if name in ECHO_FACTS and name not in facts:
                    facts[name] = get_fact(name)

        # Step 5: hold capacity
        hour = ev["ts"][:13]
        if decision == "HOLD":
            if self.holds_per_hour.get(hour, 0) >= self.hold_cap:
                decision, reasons = "APPROVE", ["HOLD_CAPACITY_EXCEEDED"]
            else:
                self.holds_per_hour[hour] = self.holds_per_hour.get(hour, 0) + 1

        # Step 6: freeze
        actions = []
        if decision == "DECLINE" and freeze:
            actions = [{"type": "FREEZE", "account_id": acc}]
            self.frozen.add(acc)

        # Step 7: money effect
        internal_to = None
        if ev["type"] == "TRANSFER" and ev["rail"] == "INTERNAL":
            internal_to = ev["counterparty"]["account_id"]
        if decision == "APPROVE":
            self.balances[acc] -= amount
            if internal_to in self.balances:
                self.balances[internal_to] += amount
        elif decision == "HOLD":
            self.balances[acc] -= amount
            self.holds[ev["seq"]] = {"account": acc, "amount": amount, "to": internal_to, "open": True}

        by = f" by {', '.join(matched)}" if matched else " (no rule matched, default)"
        fact_txt = ", ".join(f"{k}={_fmt(v)}" for k, v in facts.items())
        return {"decision": decision, "reason_codes": reasons, "matched_rules": matched, "actions": actions,
                "balance_after": self.balances[acc], "facts": facts,
                "explanation": f"{decision}{by} ({', '.join(reasons)}); facts: {fact_txt or 'none'}."}

    def _verdict(self, ev):
        ref = ev["ref_seq"]
        hold = self.holds.get(ref)
        if hold and hold["open"]:
            hold["open"] = False
            if ev["verdict"] == "FRAUD":
                self.balances[hold["account"]] += hold["amount"]  # released
            elif hold["to"] in self.balances:
                self.balances[hold["to"]] += hold["amount"]       # captured, credit internal payee
        target = self.by_seq.get(ref)
        if ev["verdict"] == "FRAUD" and target and target.get("type") == "TRANSFER":
            self.fraud_payees.add(target["counterparty"]["account_id"])


def _fmt(v):
    if v is None:
        return "null"
    if isinstance(v, bool):
        return "true" if v else "false"
    return str(v)
