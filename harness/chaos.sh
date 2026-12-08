#!/usr/bin/env bash
# Kill one API replica with SIGKILL (kill -9) in the middle of a harness run, then bring it back.
# Run in a second terminal while `docker compose run --rm harness python -m harness.check` is running.
#   ./harness/chaos.sh            # kills api1 after 40 s, restarts it 20 s later
#   ./harness/chaos.sh api2 60 30
set -euo pipefail
VICTIM=${1:-api1}
WAIT=${2:-40}
DOWN=${3:-20}
echo "chaos: waiting ${WAIT}s, then kill -9 ${VICTIM}"
sleep "$WAIT"
docker compose kill -s SIGKILL "$VICTIM"
echo "chaos: ${VICTIM} killed at $(date +%T); traffic continues on the other replica via nginx"
sleep "$DOWN"
docker compose start "$VICTIM"
echo "chaos: ${VICTIM} restarted at $(date +%T)"
