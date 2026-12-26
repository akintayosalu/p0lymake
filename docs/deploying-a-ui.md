# Deploying a UI: Cloudflare + Lightsail + Caddy + pull deploys

A reusable guide distilled from putting the POLYMAKE explorer online at
https://polymake.akintayosalu.com (2026-12-25/26). The project-specific steps are in
[runbook-server.md](runbook-server.md); the scripts and units are in [`deploy/`](../deploy/).

The recipe suits one person's project: one VM, no Kubernetes, no deploy secrets in CI. Copy
`deploy/` and adapt it rather than writing from scratch.

## The order (each step unblocks the next)
1. Domain, at Cloudflare
2. Merge the deploy kit and CI into the repo
3. Lightsail instance, static IP, firewall, snapshots
4. DNS record pointing at the static IP; check it with `dig`
5. Server setup script (as root, from a root-owned clone)
6. Copy the data in, then start the app
7. Turn on auto-deploys (once the repo is public, or add a deploy token)

## 1. Domain: use Cloudflare Registrar
- **Prefer Cloudflare.** It sells at cost (~$10–11 a year for a `.com`) and has no wait.
  **Route 53 often refuses registration on newer AWS accounts** ("We can't finish registering
  your domain"); only AWS Support can lift that. The domain doesn't have to be at AWS.
- **DNS record:** `A` record, name `<sub>` (e.g. `app`), value = the static IP, **proxy: DNS only
  (grey cloud)**, TTL Auto. The orange-cloud proxy hides client IPs from Caddy's per-IP rate
  limits, and it would need extra TLS setup.
- **Add the record only after the static IP exists.** Check it with `dig +short <sub>.<domain>`
  before running setup, because Caddy needs it to get the certificate.

## 2. AWS account pitfalls
- **Two kinds of login.** In 2026 AWS introduced a project-based sign-up: Settings shows
  Projects, Team, Billing and Support, and you sign in with Google, GitHub, Apple or Amazon.
  Each project is its own account. One email can be both a classic root login and one of these.
  Use the account where Lightsail already works: sign in at
  https://signin.aws.amazon.com/console, choose **Root user**, then email and password.
- **New accounts are held while AWS verifies them,** for up to 2 days. CloudShell, domains and
  sometimes Lightsail fail with "verification in progress". Wait, and don't create more
  accounts to get around it.
- **The new console hides the account ID.** Find it with `aws sts get-caller-identity` in
  CloudShell.
- **Turn on MFA on the root user, and set a budget alert or spend limit** (~$50/month).

## 3. Lightsail
- **Instance:** region us-east-1, Linux/Unix, **OS Only, Ubuntu 24.04 LTS**, sized for the app.
  8 GB is about $40/month. **Name it at creation; it can't be renamed** (the name doesn't matter
  functionally).
- **SSH key:** make a dedicated key, then upload the `.pub`. To show `~/.ssh` in a file picker,
  press Cmd+Shift+. (or copy the `.pub` to the Desktop first).
  ```
  ssh-keygen -t ed25519 -f ~/.ssh/<proj>_lightsail -C "<proj>-lightsail"   # RSA 4096 if refused
  ssh-add --apple-use-keychain ~/.ssh/<proj>_lightsail
  ```
  Add an `~/.ssh/config` entry so `ssh <proj>` just works:
  ```
  Host <proj>
      HostName <static-ip>
      User ubuntu
      IdentityFile ~/.ssh/<proj>_lightsail
      IdentitiesOnly yes
      UseKeychain yes
      AddKeysToAgent yes
  ```
- **Static IP:** go to Networking, then Attach static IP. It's free while attached. Release
  leftovers, because an unattached IP is billed.
- **Firewall** (the console may show IPv4 and IPv6 in one table): SSH 22 **restricted to the
  operator's IP** (checkip.amazonaws.com), with "Allow Lightsail browser SSH" ticked as a way
  back in; HTTP 80 and HTTPS 443 open to anyone. Nothing else.
- **Turn on automatic snapshots.**

## 4. Server layout (what setup.sh does)
- **Users:**
  - `deploy` owns the code in `/srv/<proj>/app`.
  - `<proj>` runs the services and owns the data in `/srv/<proj>/data`.
  - Root installs units, the Caddyfile and sudoers **only from a root-owned clone** at
    `/root/<proj>-setup`, checked out at a reviewed sha. Otherwise a push to main could plant
    files that root installs.
- **System basics:** UTC + NTP, journald capped (2 GB), a 2 GB swap file, `ufw` allowing only
  22/80/443, and SSH password and keyboard-interactive login off (check with `sshd -T`).
- **Python:** the system Python via uv (pinned version and sha256), and
  `uv sync --frozen --no-default-groups`.
- **systemd units** per process: `Restart=on-failure`, sandboxing (`ProtectSystem=strict`,
  `ReadWritePaths=` the data folder only), `MemoryHigh`/`MemoryMax`, and `OOMScoreAdjust`
  (protect the important processes). Units are installed but **not enabled** until their data
  is in place.
- **Caddy** built with xcaddy + `github.com/mholt/caddy-ratelimit` (pin Caddy, xcaddy and the
  module commit). `admin off`, GET only (if the app is read-only), 1 KB bodies, per-IP
  `rate_limit` zones keyed on `{remote_host}`, HSTS, `encode zstd gzip`, and `reverse_proxy` to
  127.0.0.1 with `response_header_timeout`.
- **sudoers:** the deploy user can run exactly the `systemctl restart <unit>` lines and nothing
  else.

## 5. CI and auto-deploy (pull-based: no secrets in GitHub)
- **`.github/workflows/ci.yml`:** on push to main and on pull_request; `permissions: contents:
  read`; actions **pinned to commit shas**; `persist-credentials: false`; Python pinned to the
  server's version; `uv sync --locked`; lint, type check and tests; `timeout-minutes`.
- **Server timer** (`<proj>-deploy.timer`, every 2 min) runs `deploy.sh --run` as `deploy`:
  1. `git fetch` over https
  2. For a new sha, ask `GET /repos/<owner>/<repo>/commits/<sha>/check-runs` (unauthenticated;
     public repos only). Deploy only if there's at least one run and all are completed
     `success`; treat cancelled as pending.
  3. Fast-forward only.
  4. `uv sync`, then a precheck (import every entry point and load the configs).
  5. Restart only the services whose code changed (import-closure diff).
  6. Health check.
  7. On failure, roll back.
  8. Record `deployed`, `trying` and `skip` state files. Retry transient failures, and skip a
     bad sha so it can't restart services in a loop.
- **No inbound deploy port, no SSH key in CI, no GitHub secrets.** The cost is up to two
  minutes' delay.
- **While the repo is private,** deploy with a git bundle built from **the remote's main**, not
  a possibly stale local checkout:
  ```
  t=$(mktemp -d) && git init -q --bare "$t" && git -C "$t" fetch -q "$PWD" refs/remotes/origin/main:refs/heads/main
  git -C "$t" bundle create /tmp/<proj>.bundle main
  scp /tmp/<proj>.bundle <proj>:/tmp/
  # on the server:
  sudo git clone /tmp/<proj>.bundle /root/<proj>-setup
  sudo git -C /root/<proj>-setup checkout --detach <sha>
  sudo chmod 644 /tmp/<proj>.bundle
  sudo DOMAIN=<sub>.<domain> CLONE_FROM=/tmp/<proj>.bundle bash /root/<proj>-setup/deploy/setup.sh
  ```
  Once the repo is public: `git remote set-url origin https://github.com/...` on the root clone,
  then `systemctl enable --now <proj>-deploy.timer`.

## 6. Data in and first start
- **Copy SQLite stores with `VACUUM INTO`, not `.backup`.** `.backup` restarts whenever another
  process writes, so on a live store it can loop forever:
  ```
  sqlite3 -cmd ".timeout 60000" live.sqlite "VACUUM INTO '$HOME/snap.sqlite'"
  rsync -avP ~/snap.sqlite <proj>:/srv/<proj>/incoming/
  sudo install -o <proj> -g <proj> -m 640 /srv/<proj>/incoming/snap.sqlite /srv/<proj>/data/...
  sudo systemctl enable --now <proj>-app && sudo journalctl -u <proj>-app -f
  ```
- **Delete the snapshot copies afterwards,** on both the laptop and in `incoming/`.

## 7. Verify
```
curl -s -o /dev/null -D - https://<sub>.<domain> | head -1        # 503 until the app runs, then 200
sudo journalctl -u caddy --no-pager | grep -i "certificate obtained"
systemctl is-active systemd-oomd                                  # want inactive
```
- **Caddy logs 5xx responses at `ERROR` level.** Expect bots probing `/wp-…`, `/actuator/env`,
  `/.vscode/…` within minutes of the certificate being issued; certificate transparency logs
  announce the domain. That's harmless if the app serves only its own routes.

## Lessons (things that went wrong once)
- **Measure memory before setting caps.** An in-memory app capped below its real need goes
  into swap: a 1-minute load took 16 minutes, and a slow endpoint passed Caddy's 30 s timeout,
  so its page came back empty. Raise the cap with a drop-in that deploys don't touch
  (`/etc/systemd/system/<unit>.service.d/memory.conf`), and fix the app's memory properly.
- **Laptop disks fill up.** Check `df -h ~` before making snapshots.
- **Unplugging a drive under running writers:** stop each writer cleanly (one Ctrl-C, then
  wait), `lsof /Volumes/<drive>`, eject, and log the gap times.
- **A cron chain `fetch && score` skips scoring when fetch partly fails.** Branch on the exit
  code instead (for example, run score when fetch returns 0 or 1).
- **Before deleting branches or worktrees after "merged",** check that `gh pr view N --json state`
  prints `MERGED`. Gate on the value, not the exit code.

## Costs (approximate)
Lightsail 8 GB about $40/month, automatic snapshots a few dollars a month, a Cloudflare `.com`
about $10–11 a year. That's roughly $45/month in total.
