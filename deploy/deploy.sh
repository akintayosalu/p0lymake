#!/usr/bin/env bash
# POLYMAKE pull deploy: polymake-deploy.timer runs `deploy.sh --run` as the deploy user every
# 2 min. It fetches origin/main over public HTTPS (no key, no token), and deploys a new tip only
# once GitHub reports every CI check run for that exact sha as completed and successful.
#
# State in /srv/polymake/state: `deployed` (the sha the services run), `status` (last result
# and time, for the operator), `skip` (a sha not to try again: CI failed, its checks failed,
# uv sync failed 3 times running, its deploy was rolled back, or it was cut off while
# restarting), `trying` (the sha whose services are being restarted), `sync-attempts`,
# `deploy.log` (one line per step). A checkout whose HEAD differs from `deployed` (a deploy or
# rollback cut off) is put back on `deployed` before any fetch.
#
# Restart policy (deploy/restart_policy.py): the explorer every deploy; the recorder and the
# paper run only when their code, config or a shared path changed, and only if they were
# running. A failed precheck puts `deployed` back and restarts nothing; so does a failed uv sync,
# which is retried on later ticks (3 tries). A failed health check after the restart rolls back
# and restarts the same services again. Units, the Caddyfile
# and sudoers are installed by setup.sh (root) only. Paper only: nothing here sets the
# live-mode variable. Plan: docs/plans/strategies-explorer.md section 9; runbook:
# docs/runbook-server.md.
set -euo pipefail
umask 022

APP=/srv/polymake/app
STATE=/srv/polymake/state
VENV=$APP/.venv
REPO_API=https://api.github.com/repos/akintayosalu/p0lymake
HEALTH_URL=http://127.0.0.1:8765/api/health
EXPLORER_WAIT=900 # seconds: the explorer loads the wallets store before it listens
SETTLE=45         # seconds a restarted recorder or paper run must stay up, without a restart
ALL=(polymake-explorer polymake-recorder polymake-paper)
export UV_PYTHON=/usr/bin/python3 UV_PYTHON_DOWNLOADS=never GIT_TERMINAL_PROMPT=0
RUNNING=()  # services that were active before the restart
SERVICES=() # services the policy picked for this deploy

log() {
	local line
	line="$(date -u +%FT%TZ) $*"
	printf '%s\n' "$line"
	printf '%s\n' "$line" >>"$STATE/deploy.log"
}

status() { printf '%s %s\n' "$(date -u +%FT%TZ)" "$*" >"$STATE/status"; }

rotate_log() {
	if [[ -f $STATE/deploy.log ]] && (($(stat -c %s "$STATE/deploy.log") > 1000000)); then
		mv -f "$STATE/deploy.log" "$STATE/deploy.log.1"
	fi
}

# Prints success, failure or pending for the check runs of sha $1.
ci_verdict() {
	local body
	if ! body=$(curl -fsS --max-time 20 -H 'Accept: application/vnd.github+json' \
		-H 'User-Agent: polymake-deploy' "$REPO_API/commits/$1/check-runs?per_page=100"); then
		echo pending
		return
	fi
	printf '%s' "$body" | /usr/bin/python3 "$APP/deploy/ci_status.py"
}

sync_env() {
	(cd "$APP" && uv sync --frozen --no-default-groups --no-progress) || return 1
	"$VENV/bin/python" -m compileall -q "$APP/src" >/dev/null || true
}

# Imports every entry point and loads every server config, before anything is restarted.
precheck() {
	"$VENV/bin/python" - "$APP" <<'PY'
import sys
from pathlib import Path

from polymake import explorer_cli, paper_cli, runner, wallets_cli  # noqa: F401
from polymake.paper_config import load_config as load_paper

conf = Path(sys.argv[1]) / "config" / "server"
runner.load_config(conf / "recording.toml")
wallets_cli.load_config(conf / "wallets.toml")
load_paper(conf / "paper.toml")
print("precheck: imports and server configs ok")
PY
}

# The explorer if it is enabled; the recorder and the paper run only if they were running before
# the deploy (also when they failed since, so a rollback brings them back). A failed restart is
# left to the health check.
restart() {
	local svc
	for svc in "$@"; do
		if [[ $svc == polymake-explorer ]]; then
			if ! systemctl is-enabled --quiet "$svc.service"; then
				log "$svc: not enabled, not started"
				continue
			fi
		elif [[ " ${RUNNING[*]} " != *" $svc "* ]]; then
			log "$svc: was not running, not started"
			continue
		fi
		log "restart $svc"
		sudo -n /usr/bin/systemctl restart "$svc.service" || log "$svc: restart failed"
	done
}

explorer_healthy() {
	if ! systemctl is-enabled --quiet polymake-explorer.service; then
		log "explorer: not enabled, no health check"
		return 0
	fi
	local deadline=$((SECONDS + EXPLORER_WAIT))
	while ((SECONDS < deadline)); do
		if curl -fsS -o /dev/null --max-time 10 "$HEALTH_URL" 2>/dev/null; then
			log "explorer: healthy"
			return 0
		fi
		if systemctl is-failed --quiet polymake-explorer.service; then
			break
		fi
		sleep 5
	done
	log "explorer: no healthy answer from $HEALTH_URL"
	return 1
}

# $@: the services restarted. Recorder and paper: still active, with no automatic restart, after
# SETTLE seconds (a manual restart resets NRestarts). Units that were not running are skipped.
healthy() {
	local svc ok=0 settled=0
	for svc in "$@"; do
		[[ $svc == polymake-explorer ]] && continue
		if [[ " ${RUNNING[*]} " != *" $svc "* ]]; then
			continue
		fi
		if ((settled == 0)); then
			sleep "$SETTLE"
			settled=1
		fi
		if systemctl is-active --quiet "$svc.service" &&
			[[ $(systemctl show -p NRestarts --value "$svc.service") == 0 ]]; then
			log "$svc: running"
		else
			log "$svc: not running steadily after the restart"
			ok=1
		fi
	done
	if [[ " $* " == *" polymake-explorer "* ]]; then
		explorer_healthy || ok=1
	fi
	return "$ok"
}

# Paths that differ between anything that may be running ($@ but the last) and the target (last).
changed_paths() {
	local target=${*: -1} from
	for from in "${@:1:$#-1}"; do
		git diff --name-only --no-renames "$from" "$target"
	done | sort -u
}

# Restarts by the policy for the paths in $1 and checks health; RUNNING is set here.
restart_for() {
	local services=() svc
	mapfile -t services < <(printf '%s\n' "$1" | /usr/bin/python3 "$APP/deploy/restart_policy.py")
	if ((${#services[@]} == 0)); then
		log "restart policy failed: restarting everything"
		services=("${ALL[@]}")
	fi
	log "to restart: ${services[*]}"
	RUNNING=()
	for svc in "${services[@]}"; do
		if systemctl is-active --quiet "$svc.service"; then
			RUNNING+=("$svc")
		fi
	done
	SERVICES=("${services[@]}")
	restart "${services[@]}"
	healthy "${services[@]}"
}

skip() { printf '%s %s\n' "$1" "$2" >"$STATE/skip"; }

# HEAD is not `deployed`: a deploy or rollback was cut off (a reboot, a kill). Go back to
# `deployed` before anything else, so an unvetted tree never stays checked out. A sha that was
# cut off while its services restarted (`trying`) is skipped: it may be what took the box down.
recover() {
	local head=$1 deployed=$2 trying=""
	[[ -f $STATE/trying ]] && trying=$(<"$STATE/trying")
	log "HEAD $head is not the deployed $deployed: going back to it"
	if [[ $trying == "$head" ]]; then
		log "$head was cut off while restarting: skipped"
		skip "$head" interrupted
	fi
	local changed
	changed=$(changed_paths "$head" "$deployed")
	git reset --hard --quiet "$deployed"
	if ! sync_env; then
		log "uv sync of $deployed failed: look at the venv"
		status "recovery: uv sync of $deployed failed"
		exit 1
	fi
	if restart_for "$changed"; then
		status "recovered: back on $deployed"
	else
		status "recovered to $deployed but unhealthy: look at journalctl -u <service>"
	fi
	rm -f "$STATE/trying"
	exit 0
}

# Counts consecutive uv sync failures of sha $1; prints the new count.
sync_attempt() {
	local n=0
	if [[ -f $STATE/sync-attempts && $(cut -d' ' -f1 "$STATE/sync-attempts") == "$1" ]]; then
		n=$(cut -d' ' -f2 "$STATE/sync-attempts")
	fi
	n=$((n + 1))
	printf '%s %s\n' "$1" "$n" >"$STATE/sync-attempts"
	echo "$n"
}

run() {
	exec 9>"$STATE/deploy.lock"
	flock -n 9 || exit 0 # a manual deploy or the wallets job (shared) holds it
	rotate_log
	if systemctl is-active --quiet polymake-wallets.service; then
		exit 0 # between the wallets job's steps; the next tick retries
	fi
	cd "$APP"
	if [[ -n $(git status --porcelain --untracked-files=no) ]]; then
		log "refused: $APP has local changes (git status)"
		status "refused: local changes in $APP"
		exit 1
	fi
	local deployed head new
	head=$(git rev-parse HEAD)
	if [[ -f $STATE/deployed ]]; then
		deployed=$(<"$STATE/deployed")
	else
		deployed=$head
		printf '%s\n' "$deployed" >"$STATE/deployed"
	fi
	if [[ $head != "$deployed" ]]; then
		recover "$head" "$deployed"
	fi
	if ! timeout 120 git fetch --quiet origin main 2>/dev/null; then
		status "fetch failed (repo private or GitHub unreachable); deployed $deployed"
		exit 0
	fi
	new=$(git rev-parse refs/remotes/origin/main)
	local skipped=""
	[[ -f $STATE/skip ]] && skipped=$(cut -d' ' -f1 "$STATE/skip")
	if [[ $new == "$deployed" || $new == "$skipped" ]]; then
		exit 0 # nothing to do; quiet, it runs every 2 min
	fi
	if ! git merge-base --is-ancestor "$deployed" "$new"; then
		log "refused: $new does not fast-forward from $deployed"
		status "refused: $new is not a fast-forward of $deployed"
		exit 1
	fi
	case $(ci_verdict "$new") in
	success) log "CI passed for $new" ;;
	failure)
		log "CI failed for $new: not deployed"
		skip "$new" ci-failed
		status "CI failed for $new; deployed $deployed"
		exit 0
		;;
	*)
		status "waiting for CI on $new; deployed $deployed"
		exit 0
		;;
	esac

	log "deploying $deployed..$new"
	local changed n
	changed=$(changed_paths "$deployed" "$new")
	git reset --hard --quiet "$new"
	if ! sync_env; then
		n=$(sync_attempt "$new")
		log "uv sync failed for $new (attempt $n of 3): back to $deployed, nothing restarted"
		git reset --hard --quiet "$deployed"
		sync_env || log "uv sync of $deployed failed too: look at the venv"
		if ((n >= 3)); then
			skip "$new" sync-failed
			status "uv sync failed 3 times for $new: skipped; deployed $deployed"
		else
			status "uv sync failed for $new (attempt $n of 3), retrying; deployed $deployed"
		fi
		exit 1
	fi
	rm -f "$STATE/sync-attempts"
	if ! precheck; then
		log "checks failed for $new: back to $deployed, nothing restarted"
		skip "$new" checks-failed
		git reset --hard --quiet "$deployed"
		sync_env || log "uv sync of $deployed failed too: look at the venv"
		status "checks failed for $new; deployed $deployed"
		exit 1
	fi

	printf '%s\n' "$new" >"$STATE/trying"
	if restart_for "$changed"; then
		printf '%s\n' "$new" >"$STATE/deployed"
		rm -f "$STATE/trying"
		log "deployed $new"
		status "deployed $new"
		exit 0
	fi

	log "unhealthy after the restart: rolling back to $deployed"
	skip "$new" unhealthy
	git reset --hard --quiet "$deployed"
	sync_env || log "uv sync of $deployed failed: restarting anyway"
	restart "${SERVICES[@]}"
	if healthy "${SERVICES[@]}"; then
		log "rolled back to $deployed; $new is not deployed"
		status "rolled back: $new was unhealthy; deployed $deployed"
	else
		log "rolled back to $deployed but still unhealthy: look at journalctl -u <service>"
		status "rolled back from $new but unhealthy; deployed $deployed"
	fi
	rm -f "$STATE/trying"
	exit 1
}

main() {
	case ${1:-} in
	--run) run ;;
	*)
		echo "usage: deploy.sh --run (started by polymake-deploy.timer)" >&2
		exit 2
		;;
	esac
}

# All work happens inside main, which bash has read in full before calling it: a deploy may
# replace this file on disk while it runs.
main "$@"
# shellcheck disable=SC2317  # reached; stops bash reading a replaced file
exit
