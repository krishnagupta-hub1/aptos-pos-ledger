# Krishna's task list — when to step in

Goal: submit `KrishnaGupta_P2.zip` by **11:00 on Wed 9 Dec** (hard deadline 12:00).

**Status (Tue 19:35):** the build is finished early. Levels 1–3 are complete; 20 tests and the full
100k-event harness pass with a replica killed by kill -9. What's left is your part.

---

## ☐ 1. Push the commits to GitHub (10 min, any time tonight)
Download the latest `aptos-pos-ledger-cpN.bundle`, then:
```
# first time only
git clone aptos-pos-ledger-cpN.bundle aptos-pos-ledger
cd aptos-pos-ledger
git remote set-url origin https://github.com/krishnagupta-hub1/aptos-pos-ledger.git
git push -u origin main

# if you already cloned an earlier bundle: put the new bundle inside the folder, then
git pull aptos-pos-ledger-cpN.bundle main
git push
```

## ☐ 2. Run it with Docker on your laptop (30 min, tonight or by 08:00)
Install Docker Desktop and start it. Then, inside the `aptos-pos-ledger` folder:
```
docker compose up --build -d
docker compose run --rm harness pytest -q                        # expect: 20 passed
docker compose run --rm harness python -m harness.check --quick  # expect: ALL PASS (~1 min)
docker compose run --rm harness python -m harness.check          # full 100k run, ~8 min, ALL PASS
```
Chaos rehearsal: start the full check, and in a **second terminal** run `./harness/chaos.sh`
(on Windows use Git Bash, or just run `docker compose kill -s SIGKILL api1`, wait 20 s, then
`docker compose start api1`). It must still say ALL PASS.
**Send Claude the output if anything says FAIL or an error appears.**

## ☐ 3. Write docs/DESIGN.md in your own words (90 min, morning)
- Read `docs/DESIGN_NOTES.md`. Write `docs/DESIGN.md` yourself, 1–2 pages, same headings.
- The rules require the doc to be your own reasoning, so don't copy-paste.
- Commit it yourself: `git add docs/DESIGN.md && git commit -m "Design doc" && git push`

## ☐ 4. Learn the code (60 min, morning)
- Use `INTERVIEW_PREP.md` (sent separately): reading order + likely panel questions.
- Ask Claude: "quiz me on my P2 solution".

## ☐ 5. Package + test the zip (20 min, by 10:30)
```
git pull   # if anything changed
git archive --format=zip --prefix=KrishnaGupta_P2/ -o ../KrishnaGupta_P2.zip HEAD
```
`git archive` gives a clean zip with one project folder and no junk. Then unzip it somewhere new,
`cd KrishnaGupta_P2`, and run `docker compose up --build` and `docker compose run --rm harness python -m harness.check --quick`.

## ☐ 6. Submit (by 11:00)
- Make the GitHub repo **public** (Settings → General → Danger Zone → Change visibility), or
  add the reviewers.
- Email `KrishnaGupta_P2.zip` to **hr.india@aptos.com**, or upload it to Google Drive and share with download
  access to **ritu.poddar@aptos.com** and **nishmita.satish@aptos.com**.
- In the email: your name, "Problem 2 – Offline-first POS ledger", the GitHub link, and one line:
  "docker compose up, then docker compose run --rm harness python -m harness.check".
