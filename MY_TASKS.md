# Krishna's task list — when to step in

Goal: submit `KrishnaGupta_P2.zip` by **11:00 on Wed 9 Dec** (hard deadline 12:00).
Claude builds the app overnight. You step in at the times below. Each slot says what to do and why it earns marks.

---

## Tonight

### ☐ 18:45–19:00 · Repo access (5 min)
- Approve the GitHub access request when it pops up, so Claude can push commits.
- If access fails: Claude will send a zip at each checkpoint, and you push it yourself.
- **Why:** commits at least every 2 h are required evidence.

### ☐ 19:00–19:30 · Set up your machine (30 min)
- Install **Docker Desktop** (if you don't have it) and start it.
- Install **Git** and **Python 3.12**.
- `git clone https://github.com/krishnagupta-hub1/aptos-pos-ledger.git`
- **Why:** the panel runs `docker compose up`, and you must have seen it work yourself.

### ☐ 19:30–20:15 · Read PLAN.md and decide two settings (45 min)
- Read sections 2, 5 and 6 of PLAN.md slowly.
- Decide, or accept the defaults:
  - Gift-card max offline overspend per card (default **2,000 minor units = ₹20/$20**).
  - Loyalty negative-balance policy (default: allow it, flag it, block burns until positive).
- Tell Claude in chat if you change either.
- **Why:** "choices made on purpose" is graded under Architecture (25 pts).

### ☐ ~21:00 · Checkpoint 1 (5 min)
- Check GitHub: commit #2 is visible.

### ☐ ~23:00 · Checkpoint 2 — Level 1 smoke test (20 min)
- `git pull` → `docker compose up --build`
- In a second terminal: `docker compose run --rm harness python check.py --quick`
- Send Claude a screenshot or paste of the output (PASS/FAIL lines).
- **Why:** catches Docker problems on *your* machine early, not at 10 am.

### ☐ 23:30 · Sleep 😴
- Claude keeps building and pushing (commits around 01:00, 03:00, 05:00).

---

## Tomorrow morning

### ☐ 07:00–07:45 · Full harness run (45 min)
- `git pull` → `docker compose down -v` → `docker compose up --build`
- `docker compose run --rm harness python check.py` (the full 100k-event run, about 5–10 min)
- `docker compose run --rm harness python check.py --chaos` (kills one replica mid-run)
- Paste the results to Claude. Everything must show **PASS**.
- **Why:** a broken invariant in the live run = automatic fail. This is your rehearsal.

### ☐ 07:45–09:15 · Rewrite the design doc in your own words (90 min)
- Open `docs/DESIGN_NOTES.md` (Claude's draft notes) and write `docs/DESIGN.md` **yourself**.
- Keep it to 1–2 pages: assumptions, component diagram, data model, consistency, failure modes, left out.
- Commit and push it yourself (the commit should be yours).
- **Why:** rules say the doc must be your reasoning; 25 pts plus the interview depend on it.

### ☐ 09:15–10:15 · Learn the code (60 min)
- Read in this order: `app/ingest.py` → `app/projector.py` → `app/dayclose.py` → `app/giftcards.py` → `app/loyalty.py` → `app/rebuild.py`.
- Ask Claude: *"quiz me with 15 interview questions on my P2 solution"*.
- **Why:** the panel will ask you to explain lines; "must be able to explain every line".

### ☐ 10:15–10:45 · Package and test the zip (30 min)
- `git pull`, then make a final commit if anything changed.
- Zip the project folder → **`KrishnaGupta_P2.zip`** (one folder inside; leave out `.venv` and `__pycache__`).
- Unzip it into a fresh folder → `docker compose up --build` → `check.py --quick` → PASS.

### ☐ 10:45–11:00 · Submit
- Email `KrishnaGupta_P2.zip` to **hr.india@aptos.com** (mention name and problem P2), **or**
- Upload it to Google Drive → share with download access to **ritu.poddar@aptos.com** and **nishmita.satish@aptos.com**, then reply to the HR email with the link.
- Include the GitHub repo link in the email (commit history is evidence). Make sure the repo is public, or add the reviewers.

---

## If something goes wrong
- Docker won't start → tell Claude the exact error.
- A FAIL in check.py → paste the full output; don't edit code blindly.
- Running out of time → submit what passes Level 1 + Level 2 by 11:30; don't miss 12:00.
