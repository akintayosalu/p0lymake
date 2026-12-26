# Runbook: the server (AWS Lightsail)

One Ubuntu 24.04 box (Lightsail, 8 GB RAM, 160 GB disk, us-east-1) runs the recorder, the paper
run and the explorer as systemd services, plus the daily wallets job as a timer. The explorer
runs in public mode on 127.0.0.1:8765, and Caddy serves it over HTTPS at `polymake.<domain>`.
The box deploys itself: every 2 min a timer fetches `main` over public HTTPS, and it deploys a
new commit once GitHub reports that commit's CI checks passed. Nothing connects in to deploy, and
GitHub holds no secret. Plan: `docs/plans/strategies-explorer.md` section 9.

Paper only: no unit, script or workflow sets the live-mode variable, and
`tests/test_architecture.py` checks every file under `deploy/`, `config/` and `.github/`. No
credentials are needed: the Polymarket APIs used are public, and so is the repo (from Monday
2026-12-28; until then see section 4).

Polymarket access from AWS was checked from us-east-1 on 2026-12-24, and every API we use works
(`docs/polymarket/cloud-access.md`).

## What runs where

| Unit | What | Enabled | On deploy |
|---|---|---|---|
| `polymake-recorder.service` | `polymake --config config/server/recording.toml` | Phase B | restarted only if its code, config or a shared path changed, and only if it was running |
| `polymake-paper.service` | `polymake-paper run --config config/server/paper.toml` | Phase B | same rule |
| `polymake-explorer.service` | `polymake-explorer --public --port 8765 --refresh-seconds 60` | Phase A | restarted every deploy |
| `polymake-wallets.timer` | runs `polymake-wallets.service` (`fetch`, then `score`) daily at 11:00 UTC | Phase B | the next run uses the new code; no deploy starts while it runs |
| `polymake-deploy.timer` | runs `polymake-deploy.service` (`deploy/deploy.sh --run`) every 2 min | once the repo is public | – |
| `caddy.service` | HTTPS for `polymake.<domain>` to 127.0.0.1:8765 | setup | – |

A "shared path" is anything under `src/polymake/events/`, `contracts/` or `store/`, plus
`pyproject.toml` and `uv.lock`. A change to one of these restarts everything. Apart from those,
`deploy/restart_policy.py` restarts a service when any module its entry point imports changed.
It finds those modules by reading the imports in `src/`.

| Path | Owner | Holds |
|---|---|---|
| `/srv/polymake/app` | `deploy` (group `polymake` can read) | the checkout of `main` and its `.venv` |
| `/srv/polymake/data/recording` | `polymake` | `events.sqlite`, `logs/`, `runs/` |
| `/srv/polymake/data/wallets` | `polymake` | `wallets.sqlite` |
| `/srv/polymake/data/paper` | `polymake` | `paper.sqlite`, its lock, `KILL` |
| `/srv/polymake/incoming` | `ubuntu` | where rsync drops stores before they are moved in |
| `/srv/polymake/state` | `deploy` | `deployed`, `status`, `skip`, `trying`, `sync-attempts`, `deploy.log`, the deploy lock (world-readable: the wallets job shares it) |
| `/root/polymake-setup` | `root` | the clone `setup.sh` runs from, at a commit you reviewed |

The services run as `polymake`. They can read the code and write only to `/srv/polymake/data`.
The `deploy` user owns the code and cannot log in. Sudo lets it run exactly three commands:
`systemctl restart` for each service (`deploy/sudoers.d/polymake-deploy`).

Root installs units, the Caddyfile and sudoers only from `/root/polymake-setup`, never from the
deploy user's checkout. A change to them on `main` therefore takes effect only when you rerun
setup (section 3), never through a deploy.

## 1. Buy the domain

Lightsail's domain search misbehaved, so don't buy the domain there. Use either:
- **Route 53** (AWS console → Route 53 → Registered domains → Register domain). This also creates
  a hosted zone for the DNS records ($0.50 a month). New AWS accounts can be refused
  ("We can't finish registering your domain"); AWS Support lifts that, or use Cloudflare.
- **Cloudflare Registrar**, which sells at cost. If you use Cloudflare DNS, set the record to
  **DNS only** (grey cloud). Through Cloudflare's proxy, Caddy would see Cloudflare's IPs, and
  the per-IP rate limits would stop working.

The explorer lives on the subdomain `polymake.<domain>`. Wait to create the record until section 2
has given you the static IP.

## 2. Create the instance

In the Lightsail console (https://lightsail.aws.amazon.com):

1. **Create instance**:
   - Region: **us-east-1** (Virginia), any zone.
   - Linux/Unix, "OS Only": **Ubuntu 24.04 LTS**.
   - Bundle: **8 GB RAM, 2 vCPUs, 160 GB SSD**.
   - Name it `polymake`.
   - Key pair: upload your own public key (`~/.ssh/id_ed25519.pub`), or download Lightsail's
     default key.
2. **Networking → Create static IP**, and attach it to `polymake`. Every address below is this
   static IP.
3. Edit **Networking → IPv4 firewall** to hold exactly these rules:

   | App | Port | Source |
   |---|---|---|
   | SSH | 22 | **your IP only** (also tick "Allow Lightsail browser SSH" to keep the browser console as a way back in) |
   | HTTP | 80 | any (Caddy's certificate challenge and the redirect to HTTPS) |
   | HTTPS | 443 | any |

   In **Networking → IPv6 firewall**, delete every rule, and create no AAAA record. Setup's ufw
   rules are IPv4-only too.
4. **Snapshots → Automatic snapshots**: turn them on at a quiet hour, for example 06:00 UTC.
   Lightsail keeps the last 7 (B8 a). A snapshot of SQLite in WAL mode is crash-consistent.
5. **DNS**: add an A record `polymake` → the static IP (TTL 300). Check it from the Mac before
   section 3, because Caddy needs it to get its certificate:
   ```
   dig +short polymake.<domain>
   ```

## 3. Run setup (as root, from a root-owned clone)

1. Pick the commit to install, and read its `deploy/` on GitHub (or in your local checkout).
2. Get that commit onto the box as root.
   - Once the repo is public:
     ```
     ssh ubuntu@<static-ip>
     sudo git clone https://github.com/akintayosalu/p0lymake.git /root/polymake-setup
     sudo git -C /root/polymake-setup checkout --detach <sha>
     ```
   - While it is private, send a bundle from the Mac instead:
     ```
     git bundle create /tmp/polymake.bundle main
     scp /tmp/polymake.bundle ubuntu@<static-ip>:/tmp/
     ssh ubuntu@<static-ip>
     sudo git clone /tmp/polymake.bundle /root/polymake-setup
     sudo git -C /root/polymake-setup checkout --detach <sha>
     sudo chmod 644 /tmp/polymake.bundle     # setup's first clone of the app reads it as deploy
     ```
3. Run setup (add `CLONE_FROM=/tmp/polymake.bundle` while the repo is private):
   ```
   sudo DOMAIN=polymake.<domain> bash /root/polymake-setup/deploy/setup.sh
   ```

Setup refuses to run from anywhere under `/srv/polymake`, or from a clone that is not owned by
root or has local changes in `deploy/`. Before installing, it shows the `git diff` of `deploy/`
since the last installed commit (`/etc/polymake/setup.sha`) and asks before going on. It
installs each unit by name, from a regular, root-owned file.

It takes about 10 minutes, most of it building Caddy. `deploy/setup.sh` does the following:
- Installs the packages, and uv from its release tarball (checked against a pinned
  sha256).
- Sets the clock to UTC with NTP, caps journald at 2 GB and adds a 2 GB swap file.
- Creates the `polymake` and `deploy` users and the folders above. It clones `main` as `deploy`
  and runs `uv sync --frozen --no-default-groups` (runtime packages only).
- Builds Caddy as an unprivileged build user, with xcaddy and every version pinned. Go checks
  each download against sum.golang.org. It then installs the Caddyfile and the units.
- Installs the sudo rule.
- Turns password and keyboard-interactive SSH logins off. A stock Lightsail image already has
  them off: setup checks the result with `sshd -T` and changes nothing else.
- Sets up ufw: 22, 80 and 443, IPv4 only.

It starts Caddy and nothing else.

Check that Caddy got its certificate. Until the explorer runs, the answer is Caddy's "starting
or busy" page:
```
curl -s -o /dev/null -D - https://polymake.<domain> | head -1   # HTTP/2 503
journalctl -u caddy -n 20 --no-pager                            # "certificate obtained successfully"
```

**Rerun setup** whenever `deploy.log` says `rerun setup.sh from the root-owned clone`, meaning a
unit, the Caddyfile or the sudo rule changed on `main`:
```
sudo git -C /root/polymake-setup fetch origin                 # once the repo is public
sudo git -C /root/polymake-setup fetch /tmp/polymake.bundle main   # while it is private (a new bundle)
sudo git -C /root/polymake-setup checkout --detach <reviewed sha>
sudo DOMAIN=polymake.<domain> bash /root/polymake-setup/deploy/setup.sh
sudo systemctl restart <the units that changed>
```
A clone made from a bundle has the bundle as its `origin`. Once the repo is public, point it at
GitHub once:
```
sudo git -C /root/polymake-setup remote set-url origin https://github.com/akintayosalu/p0lymake.git
```
Setup asks before installing. Without a terminal (for example piped), it refuses unless
`ASSUME_YES=1` is set: read the diff it printed first.

**Check that systemd-oomd is off.** It acts on memory pressure by itself and would ignore the
units' `OOMScoreAdjust` order (paper and recorder last). A stock Ubuntu 24.04 server image does
not run it:
```
systemctl is-active systemd-oomd      # "inactive" (or "could not be found") is right
sudo systemctl disable --now systemd-oomd && sudo systemctl mask systemd-oomd   # if it is active
```

## 4. Automatic deploys

Turn them on once the repo is public: `sudo systemctl enable --now polymake-deploy.timer`.
Until then the unauthenticated fetch fails, so deploy by hand (section 8, "Deploy by hand").

Every 2 min (with up to 30 s of jitter), `deploy/deploy.sh` does the following:
1. It does nothing while the wallets job runs, or while a manual deploy holds the lock
   (`/srv/polymake/state/deploy.lock`). Each wallets step holds the lock shared, so a deploy
   never changes the code under it.
2. If HEAD is not `deployed` (a deploy or rollback cut off, for example by a reboot), it goes
   back to `deployed` first, restarts by the policy and stops. A sha that was cut off while its
   services were restarting (`trying`) goes into `skip`: it may be what took the box down.
3. It fetches `origin/main`. If that equals `deployed` or the sha in `skip`, it stops there,
   quietly. A failed fetch changes nothing.
4. For a new tip, it asks GitHub's API for the check runs of that exact sha
   (`/repos/akintayosalu/p0lymake/commits/<sha>/check-runs`, no token). There must be at least
   one run, and every run must be completed with conclusion `success`.
   - While any run is pending or cancelled (a rerun may follow), it waits for the next tick.
   - On a failed run, the sha goes into `skip`, and the box waits for a newer commit.
   - It calls the API only when there is a new sha, so the 60-requests-an-hour limit is never
     near.
5. It fast-forwards and runs `uv sync --frozen --no-default-groups`.
   - A failed sync (often a network blip) goes back to `deployed`, restarts nothing, and is
     retried on the next ticks. After 3 failures in a row for the same sha, it goes into `skip`.
6. It imports every entry point and loads every server config. A failure goes back to
   `deployed`, restarts nothing, and puts the sha in `skip`.
7. It writes the sha to `trying` and restarts services by the policy table at the top. The
   explorer is restarted if it is enabled. The recorder and the paper run are restarted only if
   they were running before the deploy.
8. It checks health:
   - The explorer must answer `/api/health` within 15 min.
   - The recorder and the paper run must still be running 45 s later, with no automatic restart.
9. On success it writes the sha to `deployed`. On failure it rolls back to `deployed`, restarts
   the same services, and puts the sha in `skip`.

**Retry a skipped sha** (for example after a CI rerun passed, or once the cause is fixed):
```
cat /srv/polymake/state/skip            # "<sha> <reason>"
sudo -u deploy rm /srv/polymake/state/skip
```
The next tick tries `main`'s tip again. Only one sha is skipped at a time; a newer push on
`main` replaces it.

**Known properties:**
- The checkout is installed in place (editable). From `git reset` to the restart (mostly the
  `uv sync`, seconds to minutes), the files on disk are the new commit's. A service that is
  about to be restarted can import a new module in that window if it imports lazily. A service
  that is not restarted can't: none of the modules it imports changed, by the restart policy's
  construction.
- A rollback of the paper run across a change that stored a new kind of event can fail its
  restore (section 8).

What happened:
```
cat /srv/polymake/state/status          # last result and time, the deployed sha
tail -n 40 /srv/polymake/state/deploy.log
journalctl -u polymake-deploy -n 100 --no-pager
```

`.github/workflows/ci.yml` runs ruff, pyright and pytest on every push to `main` and every pull
request; those runs are the check runs the box waits for. A restart of the paper run or the
recorder is an outage, and over 15 min misses orders. Avoid merging changes to their code right
before a busy kickoff window, or pause deploys: `sudo systemctl stop polymake-deploy.timer`
(start it again later).

## 5. Phase A: the UI only (now until 2026-12-28)

The Mac keeps running the recorder, the paper run and the wallets cron. The server's explorer
shows a snapshot of their stores. Paths below are the Mac's usual ones: use those from your local
configs.

1. On the Mac, take consistent snapshots. `VACUUM INTO` reads the store in one read
   transaction, so it works while `run` writes; it needs free space equal to the store's size.
   (SQLite's `.backup` restarts whenever another process writes, so on the live paper store it
   may never finish.)
   ```
   sqlite3 -cmd ".timeout 60000" /Volumes/poly/polymake-paper/paper.sqlite "VACUUM INTO '$HOME/paper-snapshot.sqlite'"
   sqlite3 -cmd ".timeout 60000" ~/polymake-data/wallets.sqlite "VACUUM INTO '$HOME/wallets-snapshot.sqlite'"
   rsync -avP ~/paper-snapshot.sqlite ~/wallets-snapshot.sqlite ubuntu@<static-ip>:/srv/polymake/incoming/
   ```
2. On the server, move the snapshots in and start the explorer:
   ```
   sudo systemctl stop polymake-explorer
   sudo install -o polymake -g polymake -m 640 /srv/polymake/incoming/paper-snapshot.sqlite /srv/polymake/data/paper/paper.sqlite
   sudo install -o polymake -g polymake -m 640 /srv/polymake/incoming/wallets-snapshot.sqlite /srv/polymake/data/wallets/wallets.sqlite
   sudo rm -f /srv/polymake/data/paper/paper.sqlite-{wal,shm} /srv/polymake/data/wallets/wallets.sqlite-{wal,shm}
   sudo systemctl enable polymake-explorer
   sudo systemctl restart polymake-explorer
   journalctl -u polymake-explorer -f        # until "explorer at http://127.0.0.1:8765"
   ```
   Only the explorer, a reader, has opened the earlier copies, so their `-wal` and `-shm` files
   hold no data.
   Delete the snapshots on the Mac and in `/srv/polymake/incoming/` once the explorer has loaded.
3. Open `https://polymake.<domain>`. The stale banner says the paper store is old. That is
   expected for a snapshot. To refresh it, repeat steps 1 and 2.
4. Pre-seed the stores for Phase B, so that its final copies only send the changes:
   ```
   caffeinate -ims rsync -avP --partial /Volumes/poly/polymake-run1/events.sqlite ubuntu@<static-ip>:/srv/polymake/incoming/recording/
   caffeinate -ims rsync -avP --partial /Volumes/poly/polymake-paper/paper.sqlite ubuntu@<static-ip>:/srv/polymake/incoming/paper/
   ```
   - These are copies of live files, so they are not consistent. Nothing opens them: they are
     only the basis for Phase B's rsync. Rerunning a command resumes it.
   - Estimate the time before you start: hours ≈ GB × 8 / (upload Mbit/s × 3600 / 1000).
     Get the sizes with `du -sh` and the upload speed from any speed test. For example, 40 GB
     at 20 Mbit/s takes about 4.5 h, and 6 GB about 40 min.
   - Rerun both commands shortly before Phase B, so the changes left for it are small.

Leave the wallets timer off in Phase A. Without the recording, the server's `fetch` skips trades
and closes, and Phase B replaces its store anyway.

## 6. Phase B: move everything (after 2026-12-28)

The paper run must never run in two places. Its first poll looks back 15 min, so orders placed
during a longer gap are missed. That is why everything that can be done ahead of time is done
first, and the paper run moves before the recorder.

1. Before stopping anything:
   - Compare `config/server/paper.toml` with your Mac's `config/paper-local.toml`. Portfolios are
     restored by following name, so the followings, `[portfolio]`, `strategy` and `fee` must
     match.
   - Compare `config/server/recording.toml` with `config/run-recording.toml`.
   - If anything differs, fix the server config in a PR and let it deploy first.
   - Rerun the pre-seeds (Phase A step 4).
2. Pause deploys on the server: `sudo systemctl stop polymake-deploy.timer`.
3. On the Mac:
   - Remove the wallets cron line (`crontab -e`, then check with `crontab -l`). Make sure no
     wallets job is running (`pgrep -fl polymake-wallets`).
   - Stop the paper run with Ctrl-C and wait for its `final:` lines.
   - Stop the local explorer.
4. Copy the paper and wallets stores (a few minutes with the pre-seed). A stopped store is
   consistent: copy its `-wal` with it, but never the `-shm` or the lock.
   ```
   rsync -avP --exclude='*.lock' --exclude='*-shm' /Volumes/poly/polymake-paper/paper.sqlite* ubuntu@<static-ip>:/srv/polymake/incoming/paper/
   rsync -avP --exclude='*-shm' ~/polymake-data/wallets.sqlite* ubuntu@<static-ip>:/srv/polymake/incoming/wallets/
   ```
5. On the server, stop the explorer, move the stores in and start the paper run:
   ```
   sudo systemctl stop polymake-explorer
   sudo rm -f /srv/polymake/data/paper/paper.sqlite* /srv/polymake/data/wallets/wallets.sqlite*
   sudo install -o polymake -g polymake -m 640 -t /srv/polymake/data/paper/ /srv/polymake/incoming/paper/*
   sudo install -o polymake -g polymake -m 640 -t /srv/polymake/data/wallets/ /srv/polymake/incoming/wallets/*
   sudo systemctl enable polymake-paper
   sudo systemctl restart polymake-paper
   journalctl -u polymake-paper -f            # "restored N stored events", then "started:"
   ```
6. On the Mac, stop the recorder (Ctrl-C), then copy its store. With the pre-seed, only the
   changes are sent, but rsync still reads the whole file on both ends.
   ```
   caffeinate -ims rsync -avP --partial --exclude='*-shm' /Volumes/poly/polymake-run1/events.sqlite* ubuntu@<static-ip>:/srv/polymake/incoming/recording/
   ```
7. On the server, move the recording in and start the rest:
   ```
   sudo rm -f /srv/polymake/data/recording/events.sqlite*
   sudo install -o polymake -g polymake -m 640 -t /srv/polymake/data/recording/ /srv/polymake/incoming/recording/*
   sudo -u polymake sqlite3 /srv/polymake/data/recording/events.sqlite 'PRAGMA quick_check'   # ok (takes minutes)
   sudo systemctl enable polymake-recorder polymake-explorer polymake-wallets.timer
   sudo systemctl restart polymake-recorder polymake-explorer
   sudo systemctl start polymake-wallets.timer
   sudo systemctl start polymake-deploy.timer      # once the repo is public
   ```
   The recorder rehydrates its markets from the store.
8. Once section 7 looks right, free the space: `rm -rf /srv/polymake/incoming/*` on the server,
   and delete the Mac's snapshot files. Keep the Mac's own stores as an archive until you no
   longer need them.

## 7. Verify

```
systemctl status polymake-recorder polymake-paper polymake-explorer caddy --no-pager
systemctl list-timers polymake-wallets.timer polymake-deploy.timer
cat /srv/polymake/state/status
journalctl -u polymake-paper -n 50 --no-pager       # hourly "hour:" lines, "retention: deleted ..."
journalctl -u polymake-recorder -n 50 --no-pager    # hourly "measure:" lines
journalctl -u polymake-wallets -n 80 --no-pager     # after 11:00 UTC: "fetch:", then the score blocks
sudo -u polymake /srv/polymake/app/.venv/bin/polymake-paper status --config /srv/polymake/app/config/server/paper.toml
curl -s http://127.0.0.1:8765/api/health | python3 -m json.tool    # "stale": [] once everything runs
df -h /srv; free -h
ps -o rss=,%cpu=,args= -u polymake                  # resident memory (KB) of each service
```

- The recorder also writes `/srv/polymake/data/recording/logs/polymake.log` and
  `runs/*/measure.jsonl` (`docs/runbook-phase1.md` sections 6 and 7).
- Kill switch: `sudo -u polymake touch /srv/polymake/data/paper/KILL` (`docs/runbook-paper.md`).
- From outside: `curl -s -o /dev/null -D - https://polymake.<domain>` should show 200 with
  `strict-transport-security`. More than 120 API requests a minute from one IP get 429, and any
  method but GET gets 405.

## 8. Rollback and manual deploys

**Roll back a bad change:** revert it on GitHub (`git revert <sha>`, then push or merge). The
revert deploys like any other change. Rolling the paper run back across a change that stored a
new kind of event can fail its restore; then fix forward.

**Deploy by hand** (to a sha, while the repo is private, or after a rollback on the box). Take the
deploy lock, so the timer can't run in between:
```
sudo systemctl stop polymake-deploy.timer
SHA=<sha>
# while the repo is private, copy a bundle to /tmp/polymake.bundle first (section 3, step 2)
sudo -u deploy -H env UV_PYTHON=/usr/bin/python3 UV_PYTHON_DOWNLOADS=never \
  flock /srv/polymake/state/deploy.lock bash -c '
    set -euo pipefail
    cd /srv/polymake/app
    [[ ! -f /tmp/polymake.bundle ]] || git fetch --quiet /tmp/polymake.bundle main
    git reset --hard "$1"
    uv sync --frozen --no-default-groups
    git rev-parse HEAD > /srv/polymake/state/deployed' _ "$SHA"
sudo systemctl restart polymake-explorer
sudo systemctl try-restart polymake-paper polymake-recorder   # only if their code changed
sudo systemctl start polymake-deploy.timer                    # once the repo is public
```
To roll back on the box, use the same commands with a good sha. With the timer running, a newer
`main` that passed CI deploys again. To stay on the old commit, keep the timer stopped until the
fix is on `main`. Another way, while the repo is private: run the fetch with a read-only GitHub
token that you type at git's prompt (`git fetch https://github.com/akintayosalu/p0lymake.git
main`). Never put the token in a file, a URL saved in the git config, or the shell history.

**Pause deploys:** `sudo systemctl stop polymake-deploy.timer`. `start` it again to resume.

**Lose the whole box:** in Lightsail, create a new instance from the latest snapshot and move the
static IP to it.

## 9. Limits, logs and disk

- **Public surface:**
  - Caddy accepts GET only (405 otherwise), and request bodies of at most 1 KB.
  - Per client IP, it allows 120 `/api/*` requests and 60 other requests a minute (429 beyond).
  - It sets HSTS, compresses responses, and has its admin API off.
  - The explorer itself serves at most 8 API requests at once (503 beyond).
  - To change the numbers, edit `deploy/Caddyfile`, rerun setup, then
    `sudo systemctl restart caddy` (there is no reload without the admin API).
- **Memory caps** (estimates, plan section 9):
  - explorer `MemoryHigh=3G`/`MemoryMax=4G`, paper 3G, recorder 2G, wallets job 2.5G high/3G max.
  - Measured on 2026-12-26: the explorer needs about 5 GB, so under its 3G cap it lives in swap.
    It took 16 min to load, and `/api/markets` took 36 s, past Caddy's 30 s timeout, so the Markets
    tab came back empty. Until the explorer's memory is cut (docs/plans/explorer-memory.md), Phase A,
    with nothing else on the box, can lift the cap with a drop-in that deploys don't touch:
    ```
    sudo mkdir -p /etc/systemd/system/polymake-explorer.service.d
    printf '[Service]\nMemoryHigh=6G\nMemoryMax=7G\n' | sudo tee /etc/systemd/system/polymake-explorer.service.d/memory.conf
    sudo systemctl daemon-reload && sudo systemctl restart polymake-explorer
    ```
    Remove that file (then `daemon-reload` and restart) before Phase B.
  - When memory runs out, the kernel kills the wallets job and the explorer before the paper run
    and the recorder (`OOMScoreAdjust`).
  - `systemctl status` shows each unit's memory. Adjust the units after a few days and rerun
    setup.
- **Logs:** journald is capped at 2 GB. The recorder's own log file rotates at 50 MB × 10.
  `deploy.log` rotates at 1 MB.
- **Disk:**
  - The recorder holds about 30–45 GB at P30D. The paper store levels off at about 7–10 GB with
    P7D (`book_retention` in `config/server/paper.toml`). The wallets store is about 0.5–1 GB.
  - SQLite files don't shrink: space freed by retention is reused.
  - The recorder stops cleanly below 20 GB free.
- **Clock:** retention measures age against the system clock. Setup turns NTP on, so leave it on
  (`docs/runbook-phase1.md` section 7).

## 10. Cost (from memory, check in the console)

- Lightsail 8 GB bundle: about $40 a month. The bundle includes its transfer allowance, and the
  static IP is free while attached.
- Automatic snapshots: about $0.05 per GB-month of snapshot storage. They are incremental after
  the first.
- Domain: about $11–15 a year for a `.com`. A Route 53 hosted zone adds $0.50 a month.
- Total: about $45–50 a month.

## 11. Later hardening (not done)

- The public explorer runs as `polymake`, the same user as the writers, and can write every
  store (it needs write access to the folder for SQLite's `-shm` file). A separate read-only
  user with its own copy or a read-only `-shm` setup would contain a bug in the public process.
