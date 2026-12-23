#!/usr/bin/env bash
# Set up a mutation box worker: the keyless user that runs `mutbox worker` behind a forced-command key. Run it on the box, as root, from a checkout of this repo:
#
#   sudo mutbox/install-worker.sh                       user, tools, state directory, memory cap; idempotent
#   sudo PUBKEY=/tmp/mutbox_key.pub mutbox/install-worker.sh   also adds the caller's key, forced to mutbox-ssh, to the
#                     root-owned /etc/ssh/mutbox_authorized_keys (an sshd_config.d Match block makes sshd read only that
#                     file for the worker user); a different line for the same key is refused
#   MEMORY_MAX=3G     the cap on everything the worker user runs (a drop-in on its user slice; ssh sessions land there
#                     through pam_systemd). Size it to what the box can spare.
#   CPU_QUOTA=400%    optional: a CPU cap on the same slice (unset: none)
#   DRY_RUN=1         print each action instead of doing it (MUTBOX_UID, default 1001, stands in for the user's uid)
#
# The worker user gets no sudo, no group of anyone else's, no token, agent or cloud key: the suites it runs come from PR
# branches. Its only way in is the forced-command key. Steps for doing it by hand: docs/remote-workers.md.
set -euo pipefail
export LC_ALL=C

A=mutbox
OPT=/opt/mutbox
STATE=/var/lib/mutbox
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
MEMORY_MAX="${MEMORY_MAX:-3G}"
CPU_QUOTA="${CPU_QUOTA:-}"
DRY="${DRY_RUN:-0}"
PUBKEY="${PUBKEY:-}"
AK="${MUTBOX_AUTHORIZED_KEYS:-/etc/ssh/mutbox_authorized_keys}"      # root-owned; the override is for the tests' dry runs

die() { echo "install-worker: $*" >&2; exit 2; }
run() { if [ "$DRY" = 1 ]; then echo "+ $*"; else "$@"; fi; }

# the key is read and checked first, so a bad file changes nothing
KEYLINE=""
if [ -n "$PUBKEY" ]; then
  [ -f "$PUBKEY" ] || die "PUBKEY $PUBKEY is not a file"
  [ "$(grep -c . "$PUBKEY")" = 1 ] && grep -Eq '^(ssh-ed25519|ssh-rsa|ecdsa-sha2-nistp[0-9]+) [A-Za-z0-9+/=]+( .*)?$' "$PUBKEY" \
    || die "PUBKEY $PUBKEY is not one public key line (ssh-ed25519 AAAA... comment)"
  read -r KTYPE KBODY _ < "$PUBKEY"
  KEYLINE="restrict,command=\"$OPT/mutbox-ssh\" $KTYPE $KBODY mutbox-worker forced-command"
fi
if [ "$DRY" != 1 ]; then
  [ "$(id -u)" = 0 ] || die "run as root (sudo)"
  for t in python3 git; do command -v "$t" >/dev/null || die "$t is missing: install it first (apt-get install python3 git)"; done
  python3 -c 'import sys; sys.exit(sys.version_info < (3, 12))' || die "python3 is older than 3.12 (mutate's coverage map needs sys.monitoring)"
fi

# 1. the user: no sudo, a plain shell (sshd runs the forced command through it)
if [ "$DRY" = 1 ] || ! id "$A" >/dev/null 2>&1; then run useradd --create-home --shell /bin/sh "$A"; fi
if [ "$DRY" != 1 ]; then
  # /bin/sh (dash) reads no start-up file when sshd runs the forced command; bash would source ~/.bashrc, which suites can write
  [ "$(getent passwd "$A" | cut -d: -f7)" = /bin/sh ] || die "$A's shell is not /bin/sh: set it with usermod -s /bin/sh $A"
  extra="$(id -nG "$A" | tr ' ' '\n' | grep -vx "$A" || true)"
  [ -z "$extra" ] || die "$A is in other groups ($extra): take it out of them first"
fi

# 2. the tools, root-owned so the worker cannot change what it runs
run install -d -o root -g root -m 755 "$OPT" "$OPT/bugbait"
for tool in mutbox mutate mutbox-ssh; do run install -o root -g root -m 755 "$HERE/bin/$tool" "$OPT/$tool"; done
# a module that a later version removed or renamed must not stay behind (a dry run prints the pattern, unexpanded)
if [ "$DRY" = 1 ]; then echo "+ rm -f $OPT/bugbait/*.py"; else rm -f "$OPT"/bugbait/*.py; fi
for module in "$HERE"/bugbait/*.py; do run install -o root -g root -m 644 "$module" "$OPT/bugbait/${module##*/}"; done   # mutate loads it from beside itself

# 3. the state directory: the lock and the jobs (each job directory is made 700 by the worker)
run install -d -o "$A" -g "$A" -m 755 "$STATE"

# 4. the cap: a drop-in on the worker's user slice
if [ "$DRY" = 1 ]; then UID_N="${MUTBOX_UID:-1001}"; else UID_N="$(id -u "$A")"; fi
DROPIN="/etc/systemd/system/user-$UID_N.slice.d/50-mutbox.conf"
BODY="[Slice]
MemoryMax=$MEMORY_MAX${CPU_QUOTA:+
CPUQuota=$CPU_QUOTA}"
if [ "$DRY" = 1 ]; then
  echo "+ write $DROPIN: MemoryMax=$MEMORY_MAX${CPU_QUOTA:+ CPUQuota=$CPU_QUOTA}"
else
  install -d -m 755 "$(dirname "$DROPIN")"
  printf '%s\n' "$BODY" > "$DROPIN"
  systemctl daemon-reload
  got="$(systemctl show "user-$UID_N.slice" -p MemoryMax --value)"
  want="$(numfmt --from=iec "$MEMORY_MAX")"
  [ "$got" = "$want" ] || die "systemd did not take MemoryMax=$MEMORY_MAX for user-$UID_N.slice (it shows $got)"
fi

# 5. the key, forced to mutbox-ssh, in a root-owned file: the worker's home is the suites' to write, so a key kept there
#    could be joined by one a suite appends (a shell on the box). sshd reads this file for the worker user only.
DROPIN_SSHD=/etc/ssh/sshd_config.d/50-mutbox.conf
if [ "$DRY" = 1 ] || [ ! -e "$AK" ]; then run install -o root -g root -m 644 /dev/null "$AK"; fi
if [ "$DRY" = 1 ]; then
  echo "+ write $DROPIN_SSHD: Match User $A / AuthorizedKeysFile $AK / Match all"
  echo "+ sshd -t"
  echo "+ systemctl reload ssh"
else
  [ ! -L "$AK" ] || die "$AK is a link: refusing"
  chown root:root "$AK"; chmod 644 "$AK"
  printf 'Match User %s\n    AuthorizedKeysFile %s\nMatch all\n' "$A" "$AK" > "$DROPIN_SSHD"
  sshd -t || { rm -f "$DROPIN_SSHD"; die "sshd -t refused the config with $DROPIN_SSHD: removed it, nothing reloaded"; }
  systemctl reload ssh
  sshd -T -C "user=$A,host=localhost,addr=127.0.0.1" | grep -ix "authorizedkeysfile $AK" >/dev/null \
    || die "sshd does not read $AK for $A: check $DROPIN_SSHD"
fi
if [ -z "$KEYLINE" ]; then
  echo "install-worker: no PUBKEY: no key added (rerun with PUBKEY=file.pub)"
else
  # the same key with other options (no restrict, another command) is not "done": someone else put it there
  have="$( { [ -f "$AK" ] && grep -F " $KBODY" "$AK"; } || true)"
  if [ -n "$have" ] && [ "$have" != "$KEYLINE" ]; then
    die "$AK already holds this key with other options: $(printf '%s' "$have" | head -1 | cut -c1-60)...; remove that line first"
  elif [ -n "$have" ]; then
    echo "install-worker: key already there in $AK"
  else
    if [ "$DRY" = 1 ]; then echo "+ append to $AK: $KEYLINE"; else printf '%s\n' "$KEYLINE" >> "$AK"; fi
  fi
fi
echo "install-worker: $A ready; MemoryMax=$MEMORY_MAX on user-$UID_N.slice; tools in $OPT; state in $STATE"
