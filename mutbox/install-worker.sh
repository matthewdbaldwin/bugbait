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
#   EGRESS=no-private optional: the worker user's own connections to private, link-local, carrier-NAT, multicast and
#                     reserved addresses are rejected (the LAN, container networks, a cloud metadata address); loopback
#                     and the internet stay open. For a box that is not the worker's alone. An nftables table of its
#                     own, loaded at boot by mutbox-egress.service; the worker's subordinate uids are removed, since a
#                     socket opened under one would not be the worker's. EGRESS=off removes the rule. Unset keeps an
#                     installed rule, with its ports, and loads it again for the worker's current uid.
#   EGRESS_DENY_LOCAL_PORTS=8080,8081   with EGRESS=no-private: TCP ports closed to the worker on every address of the
#                     box itself (services the box runs or publishes)
#   BUGBAIT_COMMIT=SHA  the commit these files are from, for `mutate-job where` to compare with its caller's (unset: the
#                     checkout's HEAD; a copy with no .git records none)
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
EGRESS="${EGRESS:-}"
DENY_PORTS="${EGRESS_DENY_LOCAL_PORTS:-}"
SYSTEMD=/etc/systemd/system
EGRESS_RULES="${MUTBOX_EGRESS_RULES:-/etc/mutbox/egress.nft}"      # the override is for the tests' dry runs
EGRESS_UNIT_NAME=mutbox-egress.service
EGRESS_UNIT="$SYSTEMD/$EGRESS_UNIT_NAME"
EGRESS_TABLE="inet mutbox_egress"
NFTABLES_DROPIN="$SYSTEMD/nftables.service.d/50-mutbox-egress.conf"
PORTS_NOTE="# local ports closed: "      # a line of the rules file: how a later run with no EGRESS knows the ports

die() { echo "install-worker: $*" >&2; exit 2; }
run() { if [ "$DRY" = 1 ]; then echo "+ $*"; else "$@"; fi; }

# settings are checked first, so a bad one changes nothing
case "$EGRESS" in ""|no-private|off) ;; *) die "EGRESS is $EGRESS: use no-private or off" ;; esac
[ -z "$DENY_PORTS" ] || [ "$EGRESS" = no-private ] || die "EGRESS_DENY_LOCAL_PORTS needs EGRESS=no-private"
EGRESS_KEPT=""
if [ -z "$EGRESS" ] && [ -f "$EGRESS_RULES" ]; then
  # no setting, and a rule from an earlier run: keep it, ports and all, and load it for the uid the worker has now
  EGRESS=no-private
  EGRESS_KEPT=" (kept from $EGRESS_RULES)"
  DENY_PORTS="$(sed -n "s/^$PORTS_NOTE//p" "$EGRESS_RULES")"
  # a kept file that closes ports and does not say which: rewriting it would open them without a word
  if [ -z "$DENY_PORTS" ] && grep dport "$EGRESS_RULES" >/dev/null; then
    die "$EGRESS_RULES closes ports and has no '$PORTS_NOTE' line: run again with EGRESS=no-private and EGRESS_DENY_LOCAL_PORTS"
  fi
fi
# no leading zero: nft reads 0022 as octal, and would close port 18
BAD_PORTS="EGRESS_DENY_LOCAL_PORTS is not ports with commas between (8080,8081)"
if [ -n "$DENY_PORTS" ]; then
  [[ "$DENY_PORTS" =~ ^[1-9][0-9]{0,4}(,[1-9][0-9]{0,4})*$ ]] || die "$BAD_PORTS${EGRESS_KEPT:+: $DENY_PORTS}"
  for port in ${DENY_PORTS//,/ }; do [ "$port" -le 65535 ] || die "$BAD_PORTS${EGRESS_KEPT:+: $DENY_PORTS}"; done
fi

# the commit the tools are from, for `mutbox worker-commit`
COMMIT="${BUGBAIT_COMMIT:-}"
[ -z "$COMMIT" ] || [[ "$COMMIT" =~ ^[0-9a-f]{40}$ ]] || die "BUGBAIT_COMMIT is not a 40-hex commit: $COMMIT"
# .git is asked for first: without it git would answer with whatever repo holds this folder
if [ -z "$COMMIT" ] && [ -e "$HERE/.git" ]; then COMMIT="$(git -C "$HERE" rev-parse --verify HEAD 2>/dev/null || true)"; fi
record_commit() {
  if [ -z "$COMMIT" ]; then
    local why="not a checkout"
    if [ -e "$HERE/.git" ]; then why="git could not read HEAD of $HERE"; fi
    echo "install-worker: no commit to record ($why): set BUGBAIT_COMMIT, or \`mutate-job where\` cannot compare this box"
  elif [ "$DRY" = 1 ]; then
    echo "+ write $OPT/commit: $COMMIT"
  else
    printf '%s\n' "$COMMIT" > "$OPT/commit"
    chmod 644 "$OPT/commit"
  fi
}

# processes with uid $1 (real, effective or saved: a signal is allowed on any of them) outside that user's own systemd
# slice: another service's, such as a container whose image runs as the same number. One "pid N: command" per line.
# MUTBOX_PROC stands in for /proc in the tests.
foreign_uid_procs() {
  local uid="$1" proc="${MUTBOX_PROC:-/proc}" d cgroup
  for d in "$proc"/[0-9]*; do
    cgroup="$({ cat "$d/cgroup"; } 2>/dev/null)" || continue      # gone since the listing
    case "$cgroup" in *"/user-$uid.slice"*) continue ;; esac
    { awk -v u="$uid" '$1 == "Uid:" && ($2 == u || $3 == u || $4 == u) { found = 1 } END { exit !found }' "$d/status"; } 2>/dev/null || continue
    echo "pid ${d##*/}: $({ tr '\0' ' ' < "$d/cmdline"; } 2>/dev/null | cut -c1-80 | sed 's/ *$//')"
  done
}

# the subordinate id ranges file $1 gives to user $2 (by name or by uid $3), one "FIRST-LAST" per line
subid_ranges() {
  local file="$1" name="$2" uid="$3" who first count
  [ -r "$file" ] || return 0
  while IFS=: read -r who first count; do
    if [ "$who" = "$name" ] || [ "$who" = "$uid" ]; then echo "$first-$((first + count - 1))"; fi
  done < "$file"
}

# the key is read and checked too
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
NFT="$(command -v nft || true)"
if [ "$DRY" != 1 ] && [ "$EGRESS" = no-private ] && [ -z "$NFT" ]; then die "EGRESS=no-private needs nft (apt-get install nftables)"; fi

# 1. the user: no sudo, a plain shell (sshd runs the forced command through it)
CREATED=0
HOME_WAS_THERE=0
if [ "$DRY" = 1 ] || ! id "$A" >/dev/null 2>&1; then
  if [ -e "/home/$A" ]; then HOME_WAS_THERE=1; fi
  run useradd --create-home --shell /bin/sh "$A"
  CREATED=1
fi
if [ "$DRY" = 1 ]; then UID_N="${MUTBOX_UID:-1001}"; else UID_N="$(id -u "$A")"; fi
# a uid is a number, and the kernel checks nothing else: a suite could signal any other process that runs under the
# worker's. A dry run looks only when MUTBOX_PROC is set (its uid is a stand-in, not a user of this box).
if [ "$DRY" != 1 ] || [ -n "${MUTBOX_PROC:-}" ]; then
  foreign="$(foreign_uid_procs "$UID_N")"
  if [ -n "$foreign" ]; then
    n="$(printf '%s\n' "$foreign" | grep -c .)"
    first="${foreign%%$'\n'*}"
    fix="give the worker a free uid while no job runs (usermod -u N $A; chown -R $A its home and $STATE; then run this again at once), or run that service under another uid"
    if [ "$DRY" != 1 ] && [ "$CREATED" = 1 ]; then
      # this run made the user and nothing uses it yet; a home that was there before is not this run's to delete
      if [ "$HOME_WAS_THERE" = 1 ]; then undo=(userdel "$A"); else undo=(userdel --remove "$A"); fi
      if "${undo[@]}" >/dev/null 2>&1; then
        fix="the user this run made is removed again: make it yourself with a free uid (useradd --uid N --create-home --shell /bin/sh $A), then run this again"
      else
        fix="the user this run made could not be removed (userdel $A): $fix"
      fi
    fi
    [ "$n" = 1 ] && what="1 process" || what="$n processes"
    die "uid $UID_N ($A) is also the uid of $what outside the worker's own slice ($first): code the worker runs could signal them; $fix"
  fi
fi
if [ "$DRY" != 1 ]; then
  # /bin/sh (dash) reads no start-up file when sshd runs the forced command; bash would source ~/.bashrc, which suites can write
  [ "$(getent passwd "$A" | cut -d: -f7)" = /bin/sh ] || die "$A's shell is not /bin/sh: set it with usermod -s /bin/sh $A"
  extra="$(id -nG "$A" | tr ' ' '\n' | grep -vx "$A" || true)"
  [ -z "$extra" ] || die "$A is in other groups ($extra): take it out of them first"
fi

# 2. the tools, root-owned so the worker cannot change what it runs
run install -d -o root -g root -m 755 "$OPT" "$OPT/bugbait"
run rm -f "$OPT/commit"      # first: an install that stops half way, or has no commit, leaves no older one behind
for tool in mutbox mutate mutbox-ssh; do run install -o root -g root -m 755 "$HERE/bin/$tool" "$OPT/$tool"; done
# a module that a later version removed or renamed must not stay behind (a dry run prints the pattern, unexpanded)
if [ "$DRY" = 1 ]; then echo "+ rm -f $OPT/bugbait/*.py"; else rm -f "$OPT"/bugbait/*.py; fi
for module in "$HERE"/bugbait/*.py; do run install -o root -g root -m 644 "$module" "$OPT/bugbait/${module##*/}"; done   # mutate loads it from beside itself
record_commit

# 3. the state directory: the lock and the jobs (each job directory is made 700 by the worker)
run install -d -o "$A" -g "$A" -m 755 "$STATE"

# 4. the cap: a drop-in on the worker's user slice
DROPIN="$SYSTEMD/user-$UID_N.slice.d/50-mutbox.conf"
BODY="[Slice]
MemoryMax=$MEMORY_MAX${CPU_QUOTA:+
CPUQuota=$CPU_QUOTA}"
if [ "$DRY" = 1 ]; then
  echo "+ remove 50-mutbox.conf from every $SYSTEMD/user-*.slice.d but user-$UID_N.slice.d"
  echo "+ write $DROPIN: MemoryMax=$MEMORY_MAX${CPU_QUOTA:+ CPUQuota=$CPU_QUOTA}"
else
  for old in "$SYSTEMD"/user-*.slice.d/50-mutbox.conf; do      # the worker's uid changed since an earlier install
    if [ -e "$old" ] && [ "$old" != "$DROPIN" ]; then rm -f "$old"; rmdir "$(dirname "$old")" 2>/dev/null || true; fi
  done
  install -d -m 755 "$(dirname "$DROPIN")"
  printf '%s\n' "$BODY" > "$DROPIN"
  systemctl daemon-reload
  got="$(systemctl show "user-$UID_N.slice" -p MemoryMax --value)"
  want="$(numfmt --from=iec "$MEMORY_MAX")"
  [ "$got" = "$want" ] || die "systemd did not take MemoryMax=$MEMORY_MAX for user-$UID_N.slice (it shows $got)"
fi

# 5. egress (optional): what the worker user's processes may connect to. Before the key, so a run that cannot restrict
#    the worker stops while nothing can yet log in as it. A table of its own: nothing else's rules are touched and no
#    ruleset is flushed. The rules name the uid as a number, so loading them at boot needs no user lookup.
EGRESS_SAYS="not restricted"
if [ "$EGRESS" = no-private ]; then
  # a process can open sockets under a subordinate uid (newuidmap), and those are not the worker's to the rule below
  if [ "$DRY" = 1 ]; then
    echo "+ remove $A's subordinate uid and gid ranges (/etc/subuid, /etc/subgid)"
  else
    for range in $(subid_ranges /etc/subuid "$A" "$UID_N"); do usermod --del-subuids "$range" "$A" || die "could not remove $A's subordinate uids $range: nothing about egress was changed"; done
    for range in $(subid_ranges /etc/subgid "$A" "$UID_N"); do usermod --del-subgids "$range" "$A" || die "could not remove $A's subordinate gids $range: nothing about egress was changed"; done
    left="$(subid_ranges /etc/subuid "$A" "$UID_N"; subid_ranges /etc/subgid "$A" "$UID_N")"
    [ -z "$left" ] || die "$A still has subordinate ids in /etc/subuid or /etc/subgid: nothing about egress was changed"
  fi
  PORTS="${DENY_PORTS//,/, }"
  NOT_PUBLIC4="0.0.0.0/8, 10.0.0.0/8, 100.64.0.0/10, 168.63.129.16, 169.254.0.0/16, 172.16.0.0/12, 192.0.0.0/24, 192.168.0.0/16, 198.18.0.0/15, 224.0.0.0/4, 240.0.0.0/4"
  NOT_PUBLIC6="fc00::/7, fe80::/10, ff00::/8"
  JUMP="meta skuid $UID_N jump worker"
  # Only packets a worker-owned socket sends reach the worker chain. A packet with no socket (the kernel's own resets
  # and ping replies, to anyone) matches no `meta skuid` test at all, so the rejects must sit behind a positive match:
  # after a bare `meta skuid != N accept` they would catch the host's own replies to the LAN.
  # The closed ports match every address of the box (fib: local), not loopback alone: a port published on 0.0.0.0 also
  # answers on the box's public address, which no range below covers.
  RULES="${DENY_PORTS:+$PORTS_NOTE$DENY_PORTS
}table $EGRESS_TABLE
delete table $EGRESS_TABLE
table $EGRESS_TABLE {
  chain worker {${PORTS:+
    fib daddr type local tcp dport { $PORTS \} reject with tcp reset}
    ip daddr 127.0.0.0/8 accept
    ip6 daddr ::1 accept
    ip daddr { $NOT_PUBLIC4 } meta l4proto tcp reject with tcp reset
    ip daddr { $NOT_PUBLIC4 } reject
    ip6 daddr { $NOT_PUBLIC6 } meta l4proto tcp reject with tcp reset
    ip6 daddr { $NOT_PUBLIC6 } reject
  }
  chain output {
    type filter hook output priority filter; policy accept;
    $JUMP
  }
}"
  # nftables.service, where a box uses it, flushes the whole ruleset when it starts, reloads or stops, and this unit
  # (started once, at boot) would not notice. So nftables.service loads the table again itself after each of them.
  # The "-" is on purpose: without it a rules file nft refuses would leave nftables.service failed, at boot too, and
  # a failed unit takes no reload. (systemd skips ExecStop after a failed start, so the box's own rules would stay.)
  NFTABLES_HOOK="# written by install-worker.sh: nftables.service flushes every table, the worker's egress rule too
[Service]
ExecStartPost=-${NFT:-/usr/sbin/nft} -f $EGRESS_RULES
ExecReload=-${NFT:-/usr/sbin/nft} -f $EGRESS_RULES
ExecStopPost=-${NFT:-/usr/sbin/nft} -f $EGRESS_RULES"
  UNIT="[Unit]
Description=Egress rule for the mutbox worker user (written by install-worker.sh)
Before=ssh.service
After=nftables.service

[Service]
Type=oneshot
RemainAfterExit=yes
ExecStart=${NFT:-/usr/sbin/nft} -f $EGRESS_RULES
ExecReload=${NFT:-/usr/sbin/nft} -f $EGRESS_RULES
ExecStop=${NFT:-/usr/sbin/nft} delete table $EGRESS_TABLE

[Install]
WantedBy=multi-user.target"
  if [ "$DRY" = 1 ]; then
    echo "+ nft -c -f $EGRESS_RULES.new"
    echo "+ write $EGRESS_RULES:"
    printf '%s\n' "$RULES" | sed 's/^ */    /'
    echo "+ write $EGRESS_UNIT: nft -f $EGRESS_RULES at boot, before ssh"
    echo "+ write $NFTABLES_DROPIN:"
    printf '%s\n' "$NFTABLES_HOOK" | sed 's/^/    /'
    echo "+ systemctl enable $EGRESS_UNIT_NAME"
    echo "+ systemctl restart $EGRESS_UNIT_NAME"
  else
    install -d -o root -g root -m 755 "$(dirname "$EGRESS_RULES")"
    printf '%s\n' "$RULES" > "$EGRESS_RULES.new"
    "$NFT" -c -f "$EGRESS_RULES.new" || { rm -f "$EGRESS_RULES.new"; die "nft refused the egress rules: nothing about egress was changed"; }
    mv "$EGRESS_RULES.new" "$EGRESS_RULES"
    printf '%s\n' "$UNIT" > "$EGRESS_UNIT"
    install -d -o root -g root -m 755 "$(dirname "$NFTABLES_DROPIN")"
    printf '%s\n' "$NFTABLES_HOOK" > "$NFTABLES_DROPIN"
    systemctl daemon-reload
    systemctl enable "$EGRESS_UNIT_NAME" >/dev/null 2>&1 || die "could not enable $EGRESS_UNIT_NAME: the rule would not come back after a reboot"
    systemctl restart "$EGRESS_UNIT_NAME" || die "$EGRESS_UNIT_NAME did not start: the worker's egress is NOT restricted (journalctl -u mutbox-egress)"
    "$NFT" list table $EGRESS_TABLE 2>/dev/null | grep "$JUMP" >/dev/null \
      || die "the egress rule is not loaded for uid $UID_N ($A): the worker's egress is NOT restricted ($NFT list table $EGRESS_TABLE)"
  fi
  EGRESS_SAYS="no-private${DENY_PORTS:+, local ports $DENY_PORTS closed}$EGRESS_KEPT"
elif [ "$EGRESS" = off ]; then
  if [ "$DRY" = 1 ] || [ -e "$EGRESS_UNIT" ]; then run systemctl disable --now "$EGRESS_UNIT_NAME"; fi
  run rm -f "$EGRESS_UNIT" "$EGRESS_RULES" "$NFTABLES_DROPIN"
  if [ "$DRY" = 1 ]; then
    echo "+ nft delete table $EGRESS_TABLE"
  else
    systemctl daemon-reload
    # the unit's stop removed the table; this is for a table loaded with no unit left to stop
    if [ -n "$NFT" ] && "$NFT" list table $EGRESS_TABLE >/dev/null 2>&1; then "$NFT" delete table $EGRESS_TABLE; fi
  fi
fi

# 6. the key, forced to mutbox-ssh, in a root-owned file: the worker's home is the suites' to write, so a key kept there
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
echo "install-worker: $A ready; MemoryMax=$MEMORY_MAX on user-$UID_N.slice; tools in $OPT; state in $STATE; egress: $EGRESS_SAYS"
