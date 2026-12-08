# The plan in simple words

## What we're building
A central "money notebook" for 300 grocery stores. Each shop's billing machine (terminal) writes down every sale, return, void, gift-card use, and loyalty-points change. When the internet goes down, the machine keeps notes and sends them all later — sometimes twice, sometimes in the wrong order, sometimes a day late.

Our server must still get **every store's daily total exactly right**.

## The 6 tricky things, and our simple answer to each

1. **The same note arrives twice.**
   Every note has a unique ID. The database refuses a second copy. Counted once, always.

2. **Notes arrive in the wrong order** (a "cancel" before the sale, a "return" before the sale).
   We put the early note in a waiting room. When the sale shows up, we apply both together.

3. **A note arrives after the day was closed at 2 am.**
   We never change a closed day. We add a "correction line" to today, pointing back to that day.

4. **A gift card is spent at two offline shops at once.**
   Before going offline, each shop gets a small "allowance" (lease) for that card. Allowances never add up to more than the balance plus a small safety limit. So the worst-case overspend is known in advance. Online use is checked exactly.

5. **Loyalty points are used at several offline shops.**
   Each shop keeps its own "earned" and "spent" counts. Balance = all earned − all spent. Adding numbers works in any order, so everyone ends up with the same balance. If it goes below zero, we flag it and block spending until it's positive again.

6. **Rebuild the totals from scratch and get the exact same answer.**
   We keep every note forever, in arrival order. Rebuilding replays them in that order and prints a fingerprint (SHA-256). Same notes → same fingerprint.

## Two servers at once
Two copies of the app run behind a load balancer. They coordinate through the database (one lock per store, not one big lock), so they never double-count, and either one can crash safely.

## Who does what

**Claude (tonight):** writes the app, the tests, the test harness, Docker setup, README, and design notes. Pushes to GitHub every ~2 hours.

**You:**
- tonight: set up Docker, read the plan, run one quick check at 11 pm, sleep
- morning: run the full check, write the design doc in your words, learn the code, zip, submit by 11

## How we get top marks
- Hard parts named before coding → this plan is the first commit ✅
- Tests that try to break it (shuffles, duplicates, two servers racing, crashes) ✅
- Every Level 1 and Level 2 item, plus loyalty from Level 3 ✅
- Clear README with limits and "next week" ideas ✅
- You can explain every choice in the interview ✅
