#!/bin/zsh
# Test locally, copy code to the Brain, test there, back up the DB, restart, and health-check.
# Usage (from the paper-trader folder on the Mac):  scripts/deploy.sh
set -euo pipefail
cd "$(dirname "$0")/.."
HOST=${BRAIN_HOST:-brain}
REMOTE=paper-trader

echo "== local tests"
.venv/bin/python -m pytest -q

echo "== copy code to $HOST"
rsync -a --delete \
  --exclude '.git' --exclude '.venv' --exclude 'venv' --exclude 'data' --exclude '__pycache__' \
  --exclude '.pytest_cache' --exclude '*.pyc' --exclude 'LLM_HANDOFF.md' \
  ./ "$HOST:$REMOTE/"

echo "== install deps and test on $HOST"
ssh "$HOST" "cd $REMOTE && ./venv/bin/pip -q install -r requirements.txt -r requirements-dev.txt && ./venv/bin/python -m pytest -q -p no:cacheprovider"

echo "== backup, install units, restart"
ssh "$HOST" "cd $REMOTE && ./venv/bin/python scripts/backup.py predeploy \
  && cp systemd/thebrain-paper-trader.service systemd/thebrain-paper-trader-backup.service systemd/thebrain-paper-trader-backup.timer systemd/thebrain-paper-trader-harvest.service ~/.config/systemd/user/ \
  && systemctl --user daemon-reload \
  && systemctl --user enable --now thebrain-paper-trader-backup.timer >/dev/null \
  && systemctl --user enable thebrain-paper-trader-harvest.service >/dev/null 2>&1 \
  && systemctl --user restart thebrain-paper-trader-harvest.service \
  && systemctl --user restart thebrain-paper-trader.service"

echo "== health check"
for i in {1..20}; do
  if ssh "$HOST" "curl -fsS http://127.0.0.1:8765/api/state >/dev/null"; then
    ssh "$HOST" "curl -fsS http://127.0.0.1:8765/api/state" ; echo
    echo "deployed OK"; exit 0
  fi
  sleep 2
done
echo "health check FAILED; see: ssh $HOST 'journalctl --user -u thebrain-paper-trader.service -n 80 --no-pager'"
exit 1
