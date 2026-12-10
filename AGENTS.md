# Byte City AI Hackathon — Team Context

Shared context for every AI agent (Claude Code, Codex/ChatGPT CLI, Gemini CLI) and teammate on this project.
Keep this file up to date. NEVER put passwords, API keys, or database URLs in this file.

## The contest
- Byte City AI Hackathon, RUET CSE Fest 2K27. Team **"JnU noobs"** (Jagannath University), 2 members.
  Sadman registered the team (registered contact → submits the form). Sajib (GitHub: `sooooojib`) writes all code
  and owns deployment.
- **Mission 01 — online preliminary: 10 Dec 2026, 6:00 PM – 10:00 PM BST.**
  - At 6:00 PM we receive an API specification (endpoints, request/response JSON, rules, errors, time limits).
  - Build an HTTP API that matches it **exactly**: field names and status codes must be identical to the spec.
  - Deploy to a public **HTTPS** URL (no localhost, no ngrok/expiring tunnels). Must have `GET /health` → HTTP 200.
  - Submit via the form before 10:00 PM: hosted base URL, GitHub repo link, **commit hash of the deployed version**.
  - Graded by automated public + hidden tests: correctness, edge cases & error handling, response time.
  - **The API must stay online and unchanged until 14 Dec 2026, 10:00 PM.** Downtime = zero on remaining tests.
    Redeploying after the deadline = score set to zero.
  - Top 40 teams advance. Ties: more hidden tests passed, then earlier submission.
- Mission 02 — onsite final: 1 Jan 2027 at RUET. 6-hour build of a web app where AI is the core. (Later.)

## Contest rules agents must respect
- No code written before 6:00 PM on 10 Dec. The project repo is created after the problem is revealed.
- Commit regularly. README must cover setup, tech stack, AI tools used (list every AI assistant: Claude Code,
  Codex, Gemini CLI, etc.), and credit all libraries.
- Both team members must be able to explain all code — keep it simple and readable.
- No hard-coded/faked outputs.

## Stack & infrastructure
- **Language/framework:** Python 3.12 + FastAPI, run with uvicorn.
- **Hosting:** Render, free plan, region **singapore**, workspace "My Workspace".
  - Create service (CLI is logged in on the leader's laptop):
    ```
    render services create --name <name> --type web_service --repo https://github.com/sooooojib/<repo> \
      --branch main --runtime python --plan free --region singapore \
      --build-command "pip install -r requirements.txt" \
      --start-command 'uvicorn main:app --host 0.0.0.0 --port $PORT' \
      --health-check-path /health --env-var PYTHON_VERSION=3.12.7 --confirm
    ```
  - Pipeline tested and working on 10 Dec (~1 min build, 0.17 s response); test service since deleted.
  - Do NOT touch the existing unrelated service `jnu-analyzer`.
  - Free plan sleeps after ~15 min idle → a cron-job.org pinger hits `/health` every 5 min until 14 Dec 10 PM.
  - Free-plan memory is wiped on restart → use a database for any data that must persist.
- **Database (only if needed):** Neon Postgres, CLI `neon` (logged in), org `org-square-surf-37009327`,
  region `aws-ap-southeast-1` (Singapore). Create a new project for the contest; do NOT touch `my-first-project`.
  Connection string goes in `.env` locally (gitignored) and in Render env var `DATABASE_URL` — never in git.
- **GitHub:** `gh` CLI logged in as `sooooojib`. Only the leader pushes code.

## Submission form fields (Google Form, seen 10 Dec) — submit ONCE, ~9:45 PM, never with test data
1. **Email** (required checkbox) — Sadman's registered account (he registered the team).
2. **Team Name** (required) — exactly: `JnU noobs`
3. **Reference ID** (required) — from the registration email (kept out of this public file).
4. **Deployed URL** (required) — must stay up for the whole judging period.
5. **GitHub Repo** (required) — must be **public**; private or broken links are not evaluated.
6. **YouTube / Drive demo video** (optional but used as the **tie-breaker**; skipping = 0 in tie-break).
   Must be viewable by anyone with the link. Teammate makes it: 2–4 min, show `/health`, demo every endpoint via
   FastAPI's `/docs` page incl. error cases, show README. Record ~9:00, link ready by 9:45 PM.
- The form has NO commit-hash field → record the deployed commit hash in the README.

## Team workflow (working on separate laptops)
- **Sajib writes all the code**, deploys, writes the README, and sends the final links to Sadman by 9:45 PM.
- **Sadman does not code.** He submits the form, and: breaks down the spec (every endpoint/field/status code/error case) in the
  shared doc, tests the live URL (public tests + edge cases) and reports bugs, proofreads the README, and makes the
  tie-breaker demo video (see form fields above).
- After submission the leader walks the teammate through the code — either member may be called for a walkthrough.
- Before every push: run the app locally (`uvicorn main:app --reload`) and check it works, then push.
- Every push to `main` redeploys on Render — never push broken code.

## Timeline tonight
| Time | Task |
|---|---|
| 6:00–6:20 | Read spec (teammate lists endpoints/cases in the doc), create repo |
| 6:20–7:00 | Skeleton + `/health` pushed, Render service live, pinger pointed at it |
| 7:00–9:00 | Build endpoints, small frequent commits |
| 9:00–9:30 | Test everything against the live URL (public tests + edge cases) |
| 9:30–9:50 | README, final deploy, record commit hash, submit form |

## After submission — FREEZE
- Render → Settings → Auto-Deploy → **Off** (or `render services update <id>` with auto-deploy disabled).
- **Nobody pushes to `main` or changes the deployment until 14 Dec 2026, 10:00 PM.**
- Keep the pinger running; check `/health` once a day.

## Status log (append as things happen)
- 10 Dec: Render, Neon, GitHub CLIs logged in on leader's laptop. Render test deploy succeeded.
- 10 Dec 6 PM: problem is "Night Watch" (fraud rule engine, POST /decide). Repo sooooojib/night-watch, Render service
  jnu-night-watch (srv-dcd9np0m7kps73avl9ag) → https://jnu-night-watch.onrender.com. Render does NOT auto-deploy on
  push (repo linked by URL): deploy with `render deploys create srv-dcd9np0m7kps73avl9ag --confirm --wait`.
- Rule compiler (COMPILE_MODE=parser_first, default): hand-written parser takes rules it is sure about → the rest go
  to Gemini (key in Render env GEMINI_API_KEY, local .env), rotating models on 429/503 → Groq. Free Gemini quota is
  ~20 req/model/day, hence parser first. Never 422: ACK with the rules compiled in
  time (6.5 s budget, 2 rules/LLM call), finish the rest in the background (30 s). Tests: tests/test_night0.py, tests/test_edges.py, tests/live_check.py URL.
