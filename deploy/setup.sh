#!/usr/bin/env bash
# POLYMAKE server bootstrap for Ubuntu 24.04 (Lightsail). Run as root, from a root-owned clone
# at a commit you reviewed (docs/runbook-server.md section 3), never from /srv/polymake/app:
# the deploy user can write that checkout, and root must not install what it wrote. Safe to run
# again; run it again after a change under deploy/systemd/, deploy/sudoers.d/ or
# deploy/Caddyfile (a deploy reports those but never installs them).
#
#   sudo DOMAIN=polymake.example.com bash /root/polymake-setup/deploy/setup.sh
#
#   DOMAIN         the explorer's host name. Unset: Caddy is installed but not started.
#   RATELIMIT_REF  override the pinned github.com/mholt/caddy-ratelimit commit (it has no tags).
#   CLONE_FROM     where the first clone of /srv/polymake/app comes from (default: the public
#                  repo; a git bundle path while the repo is private).
#   ADMIN_USER     owner of /srv/polymake/incoming, the rsync drop for stores (default: the
#                  user who ran sudo, else ubuntu).
#   UV_SHA256      override the pinned uv tarball sha256 (x86_64; Lightsail is x86_64).
#   REBUILD_CADDY=1  rebuild Caddy even if the pinned version is installed.
#   ASSUME_YES=1   install without asking after showing what changed.
#
# It starts Caddy only. docs/runbook-server.md enables the services and the deploy timer.
# No credentials: the APIs are public and the code is public. Plan:
# docs/plans/strategies-explorer.md section 9.
set -euo pipefail
umask 022
cd /

REPO_URL=https://github.com/akintayosalu/p0lymake.git
# Pins checked against the GitHub releases on 2026-12-24.
UV_VERSION=0.13.10
UV_X86_64_SHA256=bf65ac1a0af10f92c522d91ac096c7c0a39657647b155577e7836c2cbbb4526c
CADDY_VERSION=v2.11.9
XCADDY_VERSION=v0.4.7
RATELIMIT_PIN=5625512f24f6f59d6f64fb3aafe5eecff0b286db  # master, 2026-06-12
RATELIMIT=github.com/mholt/caddy-ratelimit
UNITS=(
	caddy.service
	polymake-deploy.service
	polymake-deploy.timer
	polymake-explorer.service
	polymake-paper.service
	polymake-recorder.service
	polymake-wallets.service
	polymake-wallets.timer
)
ROOT=/srv/polymake
APP=$ROOT/app
DATA=$ROOT/data
STATE=$ROOT/state
INSTALLED_SHA=/etc/polymake/setup.sha
SETUP_CLONE=/root/polymake-setup
SRC=$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd -P)
DOMAIN=${DOMAIN:-}
RATELIMIT_REF=${RATELIMIT_REF:-$RATELIMIT_PIN}
CLONE_FROM=${CLONE_FROM:-$REPO_URL}
ADMIN_USER=${ADMIN_USER:-${SUDO_USER:-ubuntu}}
UV_SHA256=${UV_SHA256:-}
[[ -n $UV_SHA256 || $(uname -m) != x86_64 ]] || UV_SHA256=$UV_X86_64_SHA256
REBUILD_CADDY=${REBUILD_CADDY:-0}
ASSUME_YES=${ASSUME_YES:-0}

step() { printf '\n== %s\n' "$*"; }
die() {
	echo "setup: $*" >&2
	exit 1
}

# Every file root installs: in SRC, owned by root, a regular file (no symlink), not writable by
# group or others.
source_file() {
	local f=$SRC/$1
	[[ -f $f && ! -L $f ]] || die "$f is missing or a symlink"
	[[ $(stat -c '%U' "$f") == root ]] || die "$f is not owned by root"
	[[ -z $(find "$f" -perm /022) ]] || die "$f is writable by group or others"
	printf '%s\n' "$f"
}

check_source() {
	[[ $SRC == "$SETUP_CLONE" ]] || die "run setup.sh from $SETUP_CLONE (root's clone), not from $SRC"
	[[ $(stat -c '%U' "$SRC") == root && -z $(find "$SRC" -maxdepth 0 -perm /022) ]] ||
		die "$SRC must be owned by root and writable only by root"
	git -C "$SRC" rev-parse --verify HEAD >/dev/null || die "$SRC is not a git clone"
	if [[ -n $(git -C "$SRC" status --porcelain -- deploy) ]]; then
		die "$SRC/deploy has local changes; use the reviewed commit as is"
	fi
}

# Shows what deploy/ changes since the last install, and asks before going on.
show_changes() {
	local new old=""
	new=$(git -C "$SRC" rev-parse HEAD)
	[[ -f $INSTALLED_SHA ]] && old=$(<"$INSTALLED_SHA")
	echo "installing deploy/ at $new (last installed: ${old:-none})"
	if [[ -n $old && $old != "$new" ]]; then
		if git -C "$SRC" cat-file -e "$old^{commit}" 2>/dev/null; then
			git -C "$SRC" --no-pager diff --stat "$old" "$new" -- deploy
			git -C "$SRC" --no-pager diff "$old" "$new" -- deploy
		else
			echo "warning: $old is not in $SRC; fetch it to see the diff" >&2
		fi
	fi
	if [[ $ASSUME_YES != 1 ]]; then
		[[ -t 0 ]] || die "no terminal to confirm on: read the diff above, then rerun with ASSUME_YES=1"
		local answer
		read -r -p "install these files? [y/N] " answer
		[[ $answer == [yY]* ]] || die "stopped; nothing installed"
	fi
}

# $1 owner, $2 group, $3 mode, $4 path. Refuses a symlink (root would chown its target); an
# existing folder is left as it is.
make_dir() {
	[[ ! -L $4 ]] || die "$4 is a symlink"
	[[ -d $4 ]] || install -d -o "$1" -g "$2" -m "$3" "$4"
}

# Key-only SSH, as on a stock Lightsail image (it changes no port and no key setting).
harden_ssh() {
	local conf=/etc/ssh/sshd_config.d/10-polymake.conf
	printf '%s\n' "# Installed by deploy/setup.sh: key-only logins." \
		"PasswordAuthentication no" "KbdInteractiveAuthentication no" >"$conf"
	if ! sshd -t; then
		rm -f "$conf"
		die "sshd rejected $conf; removed it, ssh unchanged"
	fi
	local effective
	effective=$(sshd -T)
	grep -qx 'passwordauthentication no' <<<"$effective" || die "sshd -T: password logins still on"
	grep -qx 'kbdinteractiveauthentication no' <<<"$effective" ||
		die "sshd -T: keyboard-interactive logins still on"
	grep -qx 'pubkeyauthentication yes' <<<"$effective" || die "sshd -T: key logins are off"
	systemctl try-reload-or-restart ssh.service
}

build_caddy() {
	[[ -n $RATELIMIT_REF ]] || die "set RATELIMIT_REF to a reviewed caddy-ratelimit commit"
	id polymake-build &>/dev/null ||
		useradd --system --no-create-home --shell /usr/sbin/nologin polymake-build
	local build
	build=$(mktemp -d)
	chown polymake-build: "$build"
	# Go checks every module and toolchain download against sum.golang.org.
	# shellcheck disable=SC2016  # $1..$4 expand in the inner bash
	runuser -u polymake-build -- env -i PATH=/usr/bin:/bin HOME="$build" GOPATH="$build/go" \
		GOCACHE="$build/cache" GOTOOLCHAIN=auto GOPROXY=https://proxy.golang.org,direct \
		GOSUMDB=sum.golang.org GOBIN="$build" bash -c '
			set -euo pipefail
			cd "$HOME"
			go install "github.com/caddyserver/xcaddy/cmd/xcaddy@$1"
			./xcaddy build "$2" --with "$3@$4" --output "$HOME/caddy"
		' _ "$XCADDY_VERSION" "$CADDY_VERSION" "$RATELIMIT" "$RATELIMIT_REF"
	install -o root -g root -m 755 "$build/caddy" /usr/local/bin/caddy
	chmod -R u+w "$build" # the Go module cache is read-only
	rm -rf "$build"
}

caddy_ok() {
	[[ -x /usr/local/bin/caddy ]] &&
		/usr/local/bin/caddy version | grep -q "^$CADDY_VERSION " &&
		/usr/local/bin/caddy list-modules | grep -qx 'http.handlers.rate_limit'
}

install_uv() {
	local arch tarball dir
	arch=$(uname -m) # x86_64 or aarch64
	tarball=uv-$arch-unknown-linux-gnu.tar.gz
	dir=$(mktemp -d)
	curl -fsSL --max-time 300 -o "$dir/$tarball" \
		"https://github.com/astral-sh/uv/releases/download/$UV_VERSION/$tarball"
	curl -fsSL --max-time 60 -o "$dir/$tarball.sha256" \
		"https://github.com/astral-sh/uv/releases/download/$UV_VERSION/$tarball.sha256"
	(cd "$dir" && sha256sum -c "$tarball.sha256") || die "uv tarball checksum mismatch"
	if [[ -n $UV_SHA256 ]]; then
		[[ $(sha256sum "$dir/$tarball" | cut -d' ' -f1) == "$UV_SHA256" ]] ||
			die "uv tarball does not match UV_SHA256"
	fi
	tar -xzf "$dir/$tarball" -C "$dir" --strip-components=1
	install -o root -g root -m 755 "$dir/uv" "$dir/uvx" /usr/local/bin/
	rm -rf "$dir"
}

[[ $EUID -eq 0 ]] || die "run as root (sudo)"
# shellcheck source=/dev/null
. /etc/os-release
[[ ${VERSION_ID:-} == 24.04 ]] || echo "warning: written for Ubuntu 24.04, this is ${PRETTY_NAME:-unknown}" >&2
if [[ -n $DOMAIN && ! $DOMAIN =~ ^[A-Za-z0-9.-]+$ ]]; then
	die "DOMAIN must be a host name, got: $DOMAIN"
fi
id "$ADMIN_USER" &>/dev/null || die "ADMIN_USER $ADMIN_USER does not exist"
check_source
show_changes

step "packages"
export DEBIAN_FRONTEND=noninteractive
apt-get update -q
apt-get install -y -q git curl ca-certificates python3 sqlite3 rsync ufw golang-go

step "clock: UTC with NTP (retention measures age against it)"
timedatectl set-timezone UTC
timedatectl set-ntp true

step "journald: capped at 2 GB"
install -d /etc/systemd/journald.conf.d
printf '[Journal]\nSystemMaxUse=2G\n' >/etc/systemd/journald.conf.d/polymake.conf
systemctl restart systemd-journald

step "swap: 2 GB file (for the daily score peak)"
if [[ -z $(swapon --show=NAME --noheadings) ]]; then
	[[ -f /swapfile ]] || fallocate -l 2G /swapfile
	chmod 600 /swapfile
	mkswap /swapfile >/dev/null
	swapon /swapfile
fi
grep -q '^/swapfile ' /etc/fstab || echo '/swapfile none swap sw 0 0' >>/etc/fstab

step "uv $UV_VERSION"
if [[ $(uv --version 2>/dev/null | awk '{print $2}') != "$UV_VERSION" ]]; then
	install_uv
fi

step "users: polymake (runs the services), deploy (updates the code; no login)"
id polymake &>/dev/null ||
	useradd --system --home-dir "$ROOT" --no-create-home --shell /usr/sbin/nologin polymake
id deploy &>/dev/null || useradd --create-home --shell /usr/sbin/nologin deploy
usermod --shell /usr/sbin/nologin deploy
passwd -l deploy >/dev/null

step "folders under $ROOT"
make_dir root root 755 "$ROOT"
make_dir deploy polymake 750 "$APP"
for dir in "$DATA" "$DATA/recording" "$DATA/wallets" "$DATA/paper"; do
	make_dir polymake polymake 750 "$dir"
done
make_dir deploy deploy 755 "$STATE"
make_dir "$ADMIN_USER" "$ADMIN_USER" 755 "$ROOT/incoming"
# The deploy run locks it exclusively; the wallets job shares it (read-only is enough for flock).
[[ ! -L $STATE/deploy.lock ]] || die "$STATE/deploy.lock is a symlink"
[[ -f $STATE/deploy.lock ]] || sudo -u deploy touch "$STATE/deploy.lock"
chmod 644 "$STATE/deploy.lock"

step "code: $APP (deploy's checkout of main)"
if [[ ! -d $APP/.git ]]; then
	sudo -u deploy git clone --quiet --branch main "$CLONE_FROM" "$APP"
	sudo -u deploy git -C "$APP" remote set-url origin "$REPO_URL"
fi
(cd "$APP" && sudo -u deploy -H env UV_PYTHON=/usr/bin/python3 UV_PYTHON_DOWNLOADS=never \
	uv sync --frozen --no-default-groups --no-progress)
sudo -u deploy "$APP/.venv/bin/python" -m compileall -q "$APP/src" >/dev/null || true
if [[ ! -f $STATE/deployed ]]; then
	sudo -u deploy bash -c 'git -C "$1" rev-parse HEAD >"$2"' _ "$APP" "$STATE/deployed"
fi

step "caddy $CADDY_VERSION with $RATELIMIT"
if [[ $REBUILD_CADDY == 1 ]] || ! caddy_ok; then
	build_caddy
fi
id caddy &>/dev/null ||
	useradd --system --home-dir /var/lib/caddy --create-home --shell /usr/sbin/nologin caddy
install -d -m 755 /etc/caddy
install -o root -g root -m 644 "$(source_file deploy/Caddyfile)" /etc/caddy/Caddyfile
if [[ -n $DOMAIN ]]; then
	install -d /etc/systemd/system/caddy.service.d
	printf '[Service]\nEnvironment=DOMAIN=%s\n' "$DOMAIN" >/etc/systemd/system/caddy.service.d/domain.conf
	DOMAIN=$DOMAIN /usr/local/bin/caddy validate --config /etc/caddy/Caddyfile --adapter caddyfile
fi

step "systemd units (installed; only Caddy is started)"
for unit in "${UNITS[@]}"; do
	install -o root -g root -m 644 "$(source_file "deploy/systemd/$unit")" "/etc/systemd/system/$unit"
done
systemctl daemon-reload
if [[ -n $DOMAIN || -f /etc/systemd/system/caddy.service.d/domain.conf ]]; then
	systemctl enable --quiet caddy.service
	systemctl restart caddy.service # admin API off: no reload
else
	echo "no DOMAIN: Caddy not started (rerun with DOMAIN=polymake.<your domain>)"
fi

step "sudoers: the deploy user's three restarts"
tmp=$(mktemp)
install -m 440 "$(source_file deploy/sudoers.d/polymake-deploy)" "$tmp"
visudo -cqf "$tmp" || die "deploy/sudoers.d/polymake-deploy does not parse"
install -o root -g root -m 440 "$tmp" /etc/sudoers.d/polymake-deploy
rm -f "$tmp"

step "ssh: key logins only"
harden_ssh

step "firewall (ufw): 22, 80, 443 over IPv4 only"
for port in 22 80 443; do
	ufw allow proto tcp from 0.0.0.0/0 to any port "$port" >/dev/null
done
ufw --force enable >/dev/null
ufw status

install -d -m 755 /etc/polymake
git -C "$SRC" rev-parse HEAD >"$INSTALLED_SHA"

step "done"
cat <<EOF
Installed deploy/ at $(<"$INSTALLED_SHA"). Only Caddy runs. Next (docs/runbook-server.md):
  Phase A: copy the stores in, then  systemctl enable --now polymake-explorer.service
  Deploys: once the repo is public,  systemctl enable --now polymake-deploy.timer
  Phase B: the recorder, the paper run and the wallets timer, in runbook section 6's order
A unit that changed on a rerun takes effect at its next restart.
EOF
