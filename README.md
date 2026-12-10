# Night Watch — Byte City Bank's real-time rule engine

Team **JnU noobs** (Jagannath University) · Byte City AI Hackathon, RUET CSE Fest 2K27 · Mission 01

**Live service:** https://jnu-night-watch.onrender.com (`GET /health`, `POST /decide`)

Night Watch receives every event of a simulated banking night, puts the night back in order, keeps the
ledger (balances, holds, freezes), turns the risk desk's **spoken English rules** into exact rules with an
LLM, evaluates them against features computed from the night's history, and returns the one correct
decision synchronously.

## How it works

```
POST /decide ─▶ parse JSON ─▶ validate ─▶ find night ─▶ duplicate / stale check
                                                           │
   response ◀─ store answer ◀─ decide ◀─ process in seq order ◀─ ordering buffer (gap timeout)
```

| File | What it does |
|---|---|
| `main.py` | HTTP endpoints, per-night ordering buffer, gap timeout, duplicates (`PAYLOAD_MISMATCH`, `STALE_SEQ`) |
| `validation.py` | Request schema checks → `MALFORMED_JSON`, `MISSING_FIELD`, `INVALID_FIELD`, `UNKNOWN_TYPE` |
| `night.py` | One night's state and the decision pipeline: frozen → funds → rules → hold capacity → freeze → money effect; analyst verdicts |
| `features.py` | Built-in facts (`account.balance`, `txn.hour`, `counterparty.*`, …) and every `f.*` feature over the night's history |
| `keywords.py` | The keyword table: every feature's event types, key, window and whether the current event counts |
| `rules.py` | Evaluates compiled rules: strict JSON types, missing facts → false, priority order, stop |
| `compiler.py` + `prompt.py` | **AI rule compiler**: sends spoken rules to Gemini with the keyword table and the desk's conventions, validates the JSON it returns, caches by rule text |
| `rule_parser.py` | Hand-written parser for the desk's conventions. In the default `parser_first` mode it compiles every rule it is sure about, and Gemini gets only the rest; it returns "unsure" rather than guess |

### Key design points
- **Ordering:** every night processes events strictly by `seq`. Early events wait in a buffer; a missing
  `seq` is given up after `config.gap_timeout_ms`, and a late copy of it gets `409 STALE_SEQ`.
- **Concurrency:** one asyncio event loop and one ordered queue per night, so a burst of simultaneous
  withdrawals is processed one by one against the real available balance — the bank never over-approves.
- **Idempotency:** each answer is stored under its `seq`; a duplicate gets exactly the same answer (even if the
  rules changed since). A different payload with a known `seq` gets `409 PAYLOAD_MISMATCH`. As clarified by
  the organisers, only `received_at` may differ between a duplicate and the original; everything else must match.
- **Isolation:** all state lives in a per-`session_id` object; nights share nothing (except the compile cache,
  which only maps rule text → compiled rule).
- **AI rule compiler:** rule texts are compiled once per text (cache). Because the free Gemini quota is small
  (about 20 requests per model per day), the default `COMPILE_MODE=parser_first` lets the hand-written parser
  compile every rule it is sure about, and only the rules it is unsure about go to Gemini, in parallel chunks with
  a 6 s budget inside the 8 s limit. If a model is rate-limited or busy, the next Gemini model is tried (each has
  its own quota), then Groq. Every compiled rule is checked: a feature with a window (e.g. 15 minutes) is only
  accepted if the text says that many minutes. Since the expected answer is always ACK (Rule Language §1.8), we
  never send 422: if some rules are not compiled within the budget, we ACK with the rules that did compile and keep
  compiling the rest in the background for up to 30 s, switching them on as soon as they are ready. Each AI call
  gets at most 4 s, so a backup model still fits in the budget; valid rules from a partial AI answer are kept and
  only the missing ones are asked again. While a restated rule is still compiling, the previous rule with the same
  id stands in for it (a stand-in never freezes an account). `COMPILE_MODE=llm_first` asks Gemini first and uses
  the parser only as a fallback.
- **Combining several matched rules** (organisers' clarification, 10 Dec): the strictest decision wins
  (`DECLINE` > `HOLD` > `APPROVE`); `reason_codes` holds the reasons of only the matched rules whose decision is
  that winning decision, in evaluation order, without repeats; `matched_rules` lists all matched ids in evaluation
  order. Implemented in `rules.run_rules`.

## Run locally

```bash
python3 -m venv .venv && .venv/bin/pip install -r requirements.txt
echo 'GEMINI_API_KEY=your-key' > .env          # never commit this file
set -a; . ./.env; set +a
.venv/bin/uvicorn main:app --reload             # http://localhost:8000/docs
```

Environment variables: `GEMINI_API_KEY` (or `LLM_API_KEY`), optional `LLM_BASE_URL` (any OpenAI-compatible
endpoint), `LLM_MODELS` (comma-separated, tried in order), `GROQ_API_KEY` (optional backup), `COMPILE_MODE`
(`parser_first` default, or `llm_first`), `COMPILE_BUDGET_S`, `COMPILE_CHUNK`.

## Tests

```bash
.venv/bin/python tests/test_night0.py   # replays the official practice night (P-03), compares every graded field
.venv/bin/python tests/test_edges.py    # validation, duplicates, gap timeout, 30-request rush, holds, verdicts, freeze
```
`tests/live_check.py URL` replays Night 0 (with its out-of-order wave) against a deployed service.
`tests/hard_rules.json` and `tests/hard_rules2.json` hold 25 tricky rule texts (undefined windows, typed values, Bangla, empty lists, `not`)
with their expected compiled form, used to check the AI compiler (25/25 exact) and the fallback parser.
`tests/paraphrase_exam.py [paraphrase_rules2.json] [--llm]` compiles 80 more reworded rules and compares them with the
correct answers (parser alone: 62 right, 18 declined and sent to the AI, 0 wrong). `pytest tests` also runs compile-path
and fallback tests with simulated slow or failing AI providers; set `NW_LIVE_URL` to include a live check.

## Tech stack
- Python 3.12, FastAPI, Uvicorn, httpx
- Hosting: Render (free web service, Singapore)
- AI model: Google **Gemini** (3.x Flash family) through its OpenAI-compatible API, for compiling spoken rules

## AI tools used
- **Claude Code** (Anthropic) — AI coding assistant used to design and write this code with the team.
- **OpenAI Codex** — used by a teammate to review the code and test it against simulated slow AI providers;
  its findings were fixed in this code.
- **Google Gemini API** (3.x Flash models) — runtime AI that translates the desk's English rules into the rule
  language, for the rules the hand-written parser is not sure about.
- **Groq API** (open-weight models such as gpt-oss-120b) — runtime backup for the Gemini API, used only if every
  Gemini model is unavailable.

## Credits
FastAPI, Starlette, Uvicorn, httpx, pytest (all open source). Problem, rule language and Night 0 data:
Byte City AI Hackathon, Department of CSE, RUET.

## Deployed version
Code commit deployed for evaluation: `af1dc8a` (10 Dec 2026, 9:19 PM BST). The commit after it, which is the
one on Render, only adds this README text; the code is unchanged.
