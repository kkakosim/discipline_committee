#!/usr/bin/env bash
# Update the Discipline matcher on the server, or roll back the last update.
#
#   deploy-update.sh                 update: back up the DB, pull, install, restart, health-check
#                                    (rolls the code back by itself if the new version does not start)
#   deploy-update.sh --rollback      go back to the code from before the last update
#   deploy-update.sh --rollback --restore-db
#                                    ... and also put back the database copy taken before it
#   deploy-update.sh --force         update even while a ranking or other job is running (it is interrupted)
#
# Run it as your sudo user (e.g. kkakosim) from any folder: it uses absolute paths and runs the app
# steps as the `matcher` user. It touches only /opt/discipline_committee and the discipline-matcher service.
set -euo pipefail

BASE=/opt/discipline_committee
APP=$BASE/app-src
VENV=$BASE/venv
DATA=$BASE/data/cache.sqlite3
BK=$BASE/backups
STATE=$BK/last-update.state
SVC=discipline-matcher
STATUS_URL=http://127.0.0.1:8010/api/status

say()  { printf '\n\033[1m==> %s\033[0m\n' "$*"; }
ok()   { printf '    \033[32m%s\033[0m\n' "$*"; }
warn() { printf '    \033[33m%s\033[0m\n' "$*"; }
die()  { printf '\n\033[31mERROR: %s\033[0m\n' "$*" >&2; exit 1; }
as_matcher() { sudo -u matcher -H "$@"; }

usage() { sed -n '2,13p' "$0" | sed 's/^# \{0,1\}//'; exit "${1:-0}"; }

MODE=update; RESTORE_DB=0; FORCE=0
for arg in "$@"; do
  case "$arg" in
    --rollback)   MODE=rollback ;;
    --restore-db) RESTORE_DB=1 ;;
    --force)      FORCE=1 ;;
    -h|--help)    usage 0 ;;
    *) echo "Unknown option: $arg"; usage 1 ;;
  esac
done
[[ $RESTORE_DB == 1 && $MODE != rollback ]] && die "--restore-db only goes with --rollback"

sudo -v || die "this script needs sudo"
[[ -d $APP/.git ]] || die "$APP is not a git checkout"

healthy() {  # wait up to 40 s for the app to answer
  for _ in $(seq 1 40); do
    if curl -fsS --max-time 3 "$STATUS_URL" >/dev/null 2>&1; then return 0; fi
    sleep 1
  done
  return 1
}

busy_report() {  # prints what a restart would interrupt, empty if nothing (or if the app is not running)
  curl -fsS --max-time 5 "$STATUS_URL" 2>/dev/null | python3 -c '
import json, sys
try:
    b = json.load(sys.stdin).get("busy") or {}
except Exception:
    sys.exit(0)
items = ["%s %s" % (v, k.replace("_", " ")) for k, v in b.items() if k != "any" and v]
print(", ".join(items))' || true
}

restart_and_check() {
  sudo systemctl restart "$SVC"
  if healthy; then ok "the app answers on $STATUS_URL"; return 0; fi
  return 1
}

rollback() {  # $1 = commit, $2 = backup file or empty
  local commit=$1 backup=${2:-}
  say "Rolling back the code to ${commit:0:9}"
  sudo systemctl stop "$SVC"
  as_matcher git -C "$APP" reset -q --hard "$commit"
  as_matcher "$VENV/bin/pip" install -q -r "$APP/requirements.txt"
  if [[ -n $backup ]]; then
    [[ -f $backup ]] || die "backup $backup not found"
    say "Restoring the database from $backup"
    as_matcher cp "$backup" "$DATA"
    as_matcher rm -f "$DATA-wal" "$DATA-shm"
    ok "database restored"
  fi
  sudo systemctl start "$SVC"
  if healthy; then ok "running ${commit:0:9} again"; else
    die "the app does not answer after the rollback either: see  sudo journalctl -u $SVC -n 80 --no-pager"; fi
}

if [[ $MODE == rollback ]]; then
  [[ -f $STATE ]] || die "no earlier update recorded ($STATE missing)"
  # shellcheck disable=SC1090
  source <(sudo cat "$STATE")
  backup=""; [[ $RESTORE_DB == 1 ]] && backup=$BACKUP
  if [[ $RESTORE_DB == 0 ]]; then
    warn "the database is kept as it is (add --restore-db to put back the copy from before the update:"
    warn "  $BACKUP; anything entered since then would be lost)"
  fi
  rollback "$PREV_COMMIT" "$backup"
  say "Done. The code is at ${PREV_COMMIT:0:9}; the next update pulls the newest version again."
  exit 0
fi

# ---------------- update ----------------
say "Checking for running work"
busy=$(busy_report)
if [[ -n $busy ]]; then
  if [[ $FORCE == 1 ]]; then warn "interrupting: $busy"
  else die "still running: $busy. Wait for it to finish, or run again with --force (it is interrupted)."; fi
else ok "nothing running"; fi

say "Checking the checkout"
if [[ -n $(as_matcher git -C "$APP" status --porcelain --untracked-files=no) ]]; then
  as_matcher git -C "$APP" status --short --untracked-files=no
  die "files in $APP were changed on the server; undo them (only .env may differ, and it is not in git)"
fi
branch=$(as_matcher git -C "$APP" rev-parse --abbrev-ref HEAD)
[[ $branch == HEAD ]] && die "the checkout is on a detached commit; run: sudo -u matcher git -C $APP checkout <branch>"
prev=$(as_matcher git -C "$APP" rev-parse HEAD)
ok "branch $branch at ${prev:0:9}"

say "Looking for a new version"
as_matcher git -C "$APP" fetch -q origin "$branch"
remote=$(as_matcher git -C "$APP" rev-parse "origin/$branch")
if [[ $remote == "$prev" ]]; then
  ok "already up to date (${prev:0:9}); nothing to do"
  exit 0
fi
as_matcher git -C "$APP" log --oneline "$prev..$remote" | sed 's/^/    /'

say "Backing up the database"
sudo install -d -o matcher -g matcher -m 750 "$BK"
stamp=$(date +%F-%H%M%S)
backup=$BK/pre-update-$stamp.sqlite3
as_matcher sqlite3 "$DATA" ".backup '$backup'"
ok "$backup"
printf 'PREV_COMMIT=%s\nBACKUP=%s\nBRANCH=%s\nWHEN=%s\n' "$prev" "$backup" "$branch" "$stamp" \
  | sudo -u matcher tee "$STATE" >/dev/null

say "Getting the new code and packages"
as_matcher git -C "$APP" merge -q --ff-only "origin/$branch" || die "cannot fast-forward $branch; nothing was changed"
as_matcher "$VENV/bin/pip" install -q -r "$APP/requirements.txt"
new=$(as_matcher git -C "$APP" rev-parse HEAD)
ok "now at ${new:0:9}"

say "Restarting $SVC"
if restart_and_check; then
  say "Updated ${prev:0:9} -> ${new:0:9}. Open https://matcher.synathena.io and refresh (Ctrl+F5)."
  echo "    If something is wrong:  $0 --rollback   (add --restore-db to also restore the database)"
  exit 0
fi

warn "the new version does not answer; the last log lines:"
sudo journalctl -u "$SVC" -n 30 --no-pager | sed 's/^/    /' || true
rollback "$prev" ""
die "update failed and was rolled back to ${prev:0:9} (the database was kept; database changes are additive,
so the older version reads it). Database copy from before the update: $backup"
