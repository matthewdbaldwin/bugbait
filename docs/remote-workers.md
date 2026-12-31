# Remote workers

`mutbox` runs a batch on another machine so your own stays free.

## How a run works

1. `mutbox run batch.json -- CMD` packs the working tree (tracked files with your uncommitted edits, untracked files
   git does not ignore, and `node_modules` when the box has no copy of it yet, [below](#node_modules-is-sent-once); skip
   it altogether with `--no-node-modules`) and the batch into one tar stream.
2. It pipes the stream to a transport command. On the other end, `mutbox worker` unpacks it, commits it to a throwaway
   repo and runs `mutate --isolate --batch` there.
3. Verdict lines and the exit code come back. Your tree is never written to.

A worker takes one job at a time and answers 75 (busy) to a second caller. When a job ends, the worker removes its
unpacked tree and scratch folder at once (the large part: a tree with `node_modules` is often most of a GB) and keeps
the small result files for 24 hours; a later run removes the folder after that. `MUTBOX_KEEP_TREE=1` keeps the tree too, for a look.

### Disk budget

Before a job unpacks, the worker keeps its `jobs/` folder and the [kept `node_modules`](#node_modules-is-sent-once)
inside one size budget, as well as the 24-hour limit on job folders: it drops the kept copy used longest ago, then the
oldest job folders, until both together plus this job's expected size fit the cap and the disk has the floor plus that size
free, so the cap holds even counting the job that is about to unpack. The worker holds the box lock while it does this, and a job keeps
that lock until it and everything it started has ended, so no job is running at that point and every folder is droppable. If even with every droppable folder gone less than the floor
would be free, the worker refuses the job with exit 2 and a one-line problem on stderr, before "job started". `mutate-job` reads an
exit 2 with no summary as "nothing ran on the box", runs the batch locally and keeps the box's words in `boxNote`, which says the box was skipped when the tests were red there.

| Setting | Default (60 GB disk) | Meaning |
|---|---|---|
| `MUTBOX_JOBS_MAX_GB` | half the filesystem (30 GB on a 60 GB filesystem) | Cap on everything under `jobs/` and the kept `node_modules`, together. |
| `MUTBOX_MIN_FREE_GB` | 10% of the filesystem, at least 2 GB (6 GB on a 60 GB filesystem) | Free space that must stay free; below it a job is refused. |
| `MUTBOX_JOB_ESTIMATE_GB` | largest job folder, at least 1 GB | Space this job is expected to need, on top of the floor. |
| `MUTBOX_KEEP_TREE` | unset | `1` keeps a finished job's unpacked tree for the 24 hours. |

A cap below the job estimate keeps no history: every finished folder and every kept copy the job does not use is
dropped on each run. It never causes a refusal; only the floor does.

A worker killed outright (a dropped connection, SIGTERM) leaves a `.running` file in its folder. That folder is dropped
like any other by the next worker, by size or by the 24-hour rule; the marker protects nothing, it only shows the worker did not end cleanly.

## node_modules is sent once

A box has no token for private packages, so `node_modules` goes from your machine, and it is often the largest part of a
job by far. The box keeps what it was sent and a later job sends a folder only when it changed.

**The key.** A folder that holds npm's `node_modules/.package-lock.json` is keyed by the sha256 of its path in the tree,
that file and, when the folder has one, `.prisma/client/schema.prisma` (`prisma generate` rewrites it and leaves the
lockfile alone). The root one and nested ones (`web/node_modules`) each have their own. A folder without the lockfile
(yarn, pnpm, hand-made), or one that is a symbolic link, has no key and is sent whole every time. Before it keeps a
folder, the box computes the key of what it unpacked, and refuses the job (exit 2) if that is not the key it was told.

**The exchange.** `run` sends the tree, the batch and the keys, with no bytes of the keyed folders. A box that has them
all hard-links them into the job and runs it. A box that lacks one answers 76 with the keys, before "job started", and
`run` sends once more to the same box with those folders: `mutbox: sent node_modules again: PATH` (also on a box's first
job). Just before that each folder is hashed again, and one that changed is sent whole and not kept
(`mutbox: node_modules changed during the run, sent uncached: PATH`). A folder that changes while it is being sent is not
kept and the job does not run, exit 2 (`mutbox: node_modules changed while it was sent, not kept: PATH`). A 76 that names no key, or one this run did not
list, sends every keyed folder. A second 76, or 73 (the box could not link a kept folder into the job), counts as the box
refusing: the next box is tried, and with none left the run is exit 2 "could not reach a free box" (`mutate-job` then
runs the batch here and counts the bounce as `other`).

**When a kept copy is not your folder.** The box never compares the copy's files with yours:

- A package patched by hand, with the hidden lockfile unchanged, is not sent again.
- The job's files are hard links to the kept ones, so a suite that rewrites a file inside `node_modules` in place changes
  what later jobs get. Nothing detects it.
- A suite runs as the worker user, so it can also write the cache directly.

`mutbox run --no-modules-cache` sends everything whole and uses no kept copy. `rm -r /var/lib/mutbox/modules` on the box,
while no job runs, throws them all away.

**Room.** The copies are in `modules/` under `MUTBOX_STATE`, readable by the worker user only. One cap covers the job
folders and these copies together ([Disk budget](#disk-budget), and `mutbox health`'s `disk` check), and when room is
needed the copy used longest ago goes first, before any job folder. A job's own copies are not dropped while it starts. A folder there is no room to keep is
used by its job only (`mutbox: node_modules not cached, no room: PATH`). `modules/` may be a mount of its own; where it
and `jobs/` are on two filesystems the files are copied, not linked.

A worker installed before this ignores the keys and gets no `node_modules`, so its baseline is red: run
`mutbox/install-worker.sh` on every worker before you move the `mutbox` that calls them. Nothing new is needed on the box.

## Choosing where to send it

| Setting | Meaning |
|---|---|
| `MUTBOX_TRANSPORT` | One whole transport command, for example `ssh me@host worker`. Wins over the rest. |
| `MUTBOX_HOSTS` | Comma-separated, tried in order. A bare name runs as `ssh NAME worker`; an entry with a space is a whole command. Unreachable (255) or busy (75) moves to the next. |
| neither | `ssh mutbox-worker worker`, so a `Host mutbox-worker` block in `~/.ssh/config` is all you need. |
| `MUTATE_JOB_MUTBOX=off` | `mutate-job` always runs locally. |
| `MUTBOX_ALLOW_OTHER_HOME=1` | Contact boxes although `$HOME` is not your account's home (see below). |

An empty `MUTBOX_HOSTS` does not turn remote runs off: it means "neither", so `mutbox-worker` is tried.

### A temporary HOME does not reach your boxes

ssh takes its config and keys from your account's home in the passwd database, not from `$HOME`, while `MUTBOX_HOSTS`
and `MUTBOX_TRANSPORT` are inherited from the environment. A trial meant to look like a clean machine would reach your
real workers. So when `$HOME` is unset or resolves to anywhere but the passwd home, `mutbox run` starts no transport at
all (ssh or otherwise), says so in one line and exits 2 as for a box it cannot reach; `mutate-job` then runs the batch
locally. Set `MUTBOX_ALLOW_OTHER_HOME=1` if that different home is intended (some containers and CI runners set one).

`mutate-job` also uses the box by default: if `ssh mutbox-worker` resolves on your machine, `gate` sends the batch there.

A run on a box keeps no verdict cache and gets no `--recheck-timeout`: its serial re-check has the same limit as its
shards, and timeouts are neither remembered nor read.

## Splitting the serial re-check over boxes

`mutate --isolate --shards N` runs each survivor and each timeout catch again, one at a time. List boxes in
`MUTATE_RECHECK_HOSTS` and that re-check is split between this machine and them:

    MUTATE_RECHECK_HOSTS=box-a,box-b mutate-job gate mutants.json --shards 4 -- CMD

It is off until you set it; `MUTBOX_HOSTS` does not turn it on. Entries are written as in `MUTBOX_HOSTS` (an ssh alias, or a
whole command), and a repeated one counts once. The mutations are dealt in turn over one slot here and one per host. Each
remote slot is one `mutbox run` on that host, without `--shards`, so one mutation at a time there, with the re-check's limit
rounded up to a whole second. What it sends is the commit the run snapshotted (your tracked files as they were when it began),
the untracked files git does not ignore and the root `node_modules`: not your tree as it is by then, and no other ignored file.

**A box can only confirm SURVIVED.** A mutation it calls CAUGHT, by the timeout too, is run again here, one at a time, after
the slots finish: a test that fails on a box for want of something this machine has (an ignored file, a tool's version,
memory) proves nothing. So the time saved is on survivors only; each catch a box finds costs its run there and another
here. A box's SURVIVED is taken as it stands, so a wrong one is at worst a false alarm, never a pass. A box is still sent
your code, so list only boxes you would give it to. A host listed here must be another machine: one that is this machine under
another name runs the two slots at once.

A slot's answer is used only when all of it holds, else its mutations are run here afterwards, one at a time, and stderr says
which host and why:

- its last line carries a value made for that slot (as a `--shards` worker's does), and the summary and exit code agree with its lines
- one line for each mutation sent, under the id it was sent with and naming the same file, old and new text
- every line is CAUGHT or SURVIVED

So a box that is unreachable, busy, refused (a red baseline, no room on disk), slower than the limit (a slot's baseline is not
rerun with a longer one) or that gives an incomplete answer costs time and changes no verdict. A slot that has not answered in
time is stopped: by default 600 s plus twice the longest limit for each of its mutations and commands, and with no limit,
600 s plus three times what the re-check here took, counted from when it ended; `MUTATE_RECHECK_SLOT_WAIT` sets the seconds
from the slot's start instead. Nothing a box says goes into the verdict cache.
The value shows the answer is that slot's finished run and not text a test printed.

No slot is used when the batch is run from a subdirectory of the tree, when `node_modules` is a symbolic link, with
`--no-coverage-map` or `--per-test`, or with a limit over 99999 s; an entry with an absolute path is judged here. A batch already running on a box never splits further, and
`MUTATE_JOB_MUTBOX=off` keeps `mutate-job` on this machine, slots included.

A worker installed before this answers without the value, so its slice is run here: run `mutbox/install-worker.sh` on it again.

## Try it without a second machine

    MUTBOX_TRANSPORT="env MUTBOX_STATE=/tmp/mutbox-try mutbox worker" mutbox run mutants.json -- python3 -m unittest -q test_price

Under a temporary `HOME`, add `MUTBOX_ALLOW_OTHER_HOME=1`: `mutbox` cannot tell a local transport from a remote one.

## Read this before you give a worker a key

**Whoever holds the worker key can run any code as the worker user**: the batch names the test command, and the tree is
the caller's. The forced command limits how the worker is started, not what your tests do. There is no sandbox, and no
network restriction unless you ask for one (`EGRESS`, below). Use a dedicated machine or VM, a dedicated user with no
sudo, and no credentials on the box.

## Installing a worker

The box needs Linux with systemd and OpenSSH server, Python 3.12+ and git. From a checkout of this repo on the box:

    sudo DRY_RUN=1 mutbox/install-worker.sh                    # print what it would do
    sudo PUBKEY=/path/to/caller_key.pub mutbox/install-worker.sh

It creates the user `mutbox`, installs the tools root-owned in `/opt/mutbox`, makes `/var/lib/mutbox`, caps the user's
memory (`MEMORY_MAX`, default 3G; `CPU_QUOTA` optional), and puts your key, forced to `mutbox-ssh`, in the root-owned
`/etc/ssh/mutbox_authorized_keys`. It edits sshd's config and reloads it, so read the script first.

It also records the checkout's commit in `/opt/mutbox/commit`, which `mutate-job where` compares with its caller's. From a
copy of the files with no `.git`, pass `BUGBAIT_COMMIT=SHA` (40 hex), or nothing is recorded and `where` says so.

### A box the worker shares with other services

A dedicated box is still the safe choice. On a shared one, two things matter:

- **The worker's uid must be its own.** A uid is only a number: a container whose image runs as uid 1001 and a host user
  with uid 1001 are the same user to the kernel, so a test could stop or kill that container's processes. The installer
  refuses when a process outside the worker's own slice has the worker's uid (real, effective or saved), names it, and
  installs nothing more. Give the worker a free uid while no job runs (`usermod -u N mutbox`, then `chown -R mutbox` its
  home and `/var/lib/mutbox`) and run the installer again at once: it moves the memory cap to the new uid's slice and
  loads an installed egress rule for the new uid, which until then restricts nothing. The check runs at install time
  only, so run the installer again after you add a service to the box. It also refuses a cron job or system service
  that runs as the worker: the worker's processes belong in its own login sessions.
- **`EGRESS=no-private` keeps the worker off the box's neighbours.** Connections the worker user's processes open to
  these addresses are rejected: private (`10/8`, `172.16/12`, `192.168/16`, `fc00::/7`), carrier-NAT (`100.64/10`),
  link-local (`169.254/16`, `fe80::/10`, which covers cloud metadata, plus `168.63.129.16`), multicast and broadcast
  (`224/4`, `ff00::/8`, `255.255.255.255`) and reserved (`0/8`, `192.0.0/24`, `198.18/15`, `240/4`). Loopback and the
  internet stay open. `EGRESS_DENY_LOCAL_PORTS=8080,8081` also closes TCP ports on every address of the box itself:
  services it runs, or publishes from a container.

      sudo EGRESS=no-private EGRESS_DENY_LOCAL_PORTS=8080,8081 mutbox/install-worker.sh

  It is an nftables table of its own (`inet mutbox_egress`, in `/etc/mutbox/egress.nft`), loaded at boot by
  `mutbox-egress.service`, and again by `nftables.service` itself each time it starts, reloads or stops (a drop-in,
  `nftables.service.d/50-mutbox-egress.conf`), since each of those flushes every table; no other rule on the box is
  touched. A bare `nft flush ruleset` by hand still removes it until `systemctl restart mutbox-egress`. The worker's subordinate uids and gids (`/etc/subuid`, `/etc/subgid`) are removed, because a socket opened
  under one of them is not the worker's to the rule. `EGRESS=off` removes the rule. A run with no `EGRESS` keeps an
  installed rule and its ports, and loads it again. What it does not do:
  - It does not limit the internet, loopback ports you did not list, or UDP on the box's own addresses.
  - It does not cover neighbours with public addresses: a LAN or container network that uses global IPv6, or public
    IPv4, is as reachable as the internet.
  - It matches sockets the worker user owns. A setuid program on the box that connects on a user's behalf is outside it.
  - It breaks name lookups if the box's resolver is itself at a private address (`/etc/resolv.conf`); a local stub such
    as `127.0.0.53` is fine.
  - It is not checked by `mutbox health`. If the table is flushed by hand (`nft flush ruleset`) or the unit fails at
    boot, the worker runs unrestricted until the unit is restarted; `nft list table inet mutbox_egress` shows whether
    it is loaded, and running the installer again loads and checks it.
  - A suite that needs a database or service on the LAN goes red on this worker, as it would with no network.

On the caller, add to `~/.ssh/config`:

    Host mutbox-worker
        HostName your.box.example
        User mutbox
        IdentityFile ~/.ssh/your_mutbox_key
        IdentitiesOnly yes

Check it: `ssh mutbox-worker id` should be refused with "only `worker [--shards N] [--timeout S]`, `worker-commit`,
`worker-health` or `worker-smoke` is allowed". Then run `mutbox health` (next section).

## Checking a worker's health

A full disk or a pile of processes left behind by old jobs shows up only when runs start failing. `mutbox health` asks
every box that `mutbox run` could use (`MUTBOX_TRANSPORT`, else each of `MUTBOX_HOSTS`, else `mutbox-worker`), all of
them, and exits non-zero when one is not fit to take a job:

    $ MUTBOX_HOSTS=box-a,box-b mutbox health
    box-a: ok
      disk      ok    41.2 GB free (at least 6.0 GB), job folders and kept node_modules 0.3 GB of a 30.0 GB cap
      stale     ok    none
      liveness  ok    smoke mutant CAUGHT in 2.4 s
      node      ok    Node smoke mutant CAUGHT
    box-b: FAIL
      disk      FAIL  0.0 GB free (at least 6.0 GB), job folders and kept node_modules 2.1 GB of a 30.0 GB cap: too little free
      stale     FAIL  312 processes from job folders that are gone or finished; oldest 3d 4h
      liveness  FAIL  answered with an error: exit 2: mutbox: the smoke job could not run on this box: No space left on device
      node      --    not run: the liveness check did not pass
    $ echo $?
    1

| Check | What it reads | FAIL when |
|---|---|---|
| `disk` | Free space on the filesystem holding `jobs/`, the size of `jobs/` and the kept `node_modules` together, and the cap on that. | Less is free than `--min-free-gb N` (default: the box's own floor, its `MUTBOX_MIN_FREE_GB`), or the two together are over the cap (its `MUTBOX_JOBS_MAX_GB`). |
| `stale` | The worker user's processes whose working directory or executable is in a job folder whose job is over. | There is at least one. The line gives the count and the oldest one's age. |
| `liveness` | The box's own built-in smoke job (a two-line source file, a test, one mutant the test catches), run there as any job is: unpacked tree, throwaway repo, `mutate`. | It does not come back `CAUGHT` within `--timeout SECS` (default 120). The line says which: the box did not answer, answered with an error, or returned the wrong verdict. |
| `node` | A second built-in smoke job, run by the same request once the first has passed: a package folder (`web/`) with a dependency under `web/node_modules`, a `node --test` test that needs it, and one mutant. It shows that Node runs in the job environment and that a `node_modules` folder git does not hold reaches the test. Nothing of a caller's is in it, and no vitest or jest is installed for it. | The box has no `node` on the job's `PATH` (`node not found`), the fixture cannot be written (`fixture not built`), the baseline is red, or the verdict is not `CAUGHT`. It is `not run` (exit 2, not a failure) when the worker's `mutbox` is older than the Node job (run `mutbox/install-worker.sh` on it again), and when the liveness check did not pass. The Node job has `--timeout SECS` of its own, counted from the first job's verdict: past that it is `did not answer`, and `liveness`, which times the first job only, keeps its answer. |

A box that wrote an answer and then did not end its connection within the limit has that answer read: a first verdict that is
not a pass is the wrong verdict, and a `node-smoke:` line is the `node` result. A box that gave both answers and still did
not end is not healthy: `node` is `fail` with its answer and "the box then did not end within N s", exit 1. A wrong Node
verdict keeps its own status (`wrong-verdict`, exit 1), and an answer this `mutbox` cannot read stays `not-run`, exit 2.

`health` kills no process of an old job and removes no folder but its own smoke job's; clearing a box is yours to do.

| Exit | Meaning |
|---|---|
| 0 | Every check passed on every box. |
| 1 | A check failed. A box that cannot be reached fails its own checks; the other boxes are still checked. |
| 2 | Nothing failed, but a check could not be made (`not-run`): a report that cannot be read or was cut off, a box with no `/proc`, a transport that does not end in `worker`. Also a bad flag, a setting that does not parse, or a `$HOME` that is not your account's (no box is contacted). |
| 75 | Nothing failed and nothing was unreadable, but a box was busy with a job, so it got no smoke job (liveness and node `busy`). Its disk and stale checks were still made. |

1 wins over 2, and 2 over 75. `--json` prints one line instead:

    {"ok": false, "exit": 1, "hosts": [{"host": "box-a", "ok": true,
      "disk": {"ok": true, "status": "ok", "free_bytes": 44237532364, "min_free_bytes": 6442450944, "jobs_bytes": 322122547,
               "cap_bytes": 32212254720, "detail": "41.2 GB free (at least 6.0 GB), ..."},
      "stale": {"ok": true, "status": "ok", "count": 0, "oldest_s": null, "detail": "none"},
      "liveness": {"ok": true, "status": "ok", "verdict": "CAUGHT", "seconds": 2.4, "detail": "smoke mutant CAUGHT in 2.4 s"},
      "node": {"ok": true, "status": "ok", "detail": "Node smoke mutant CAUGHT"}},
      ...]}

A `status` is one of `ok`, `fail`, `no-answer`, `error`, `wrong-verdict`, `busy`, `not-run`. A figure is `null` when the box
gave none.

From cron, every half hour, with output (and so cron's mail) only when something is wrong, a box that is busy with a job
not counting as wrong:

    */30 * * * * MUTBOX_HOSTS=box-a,box-b /path/to/bin/mutbox health > "$HOME/.mutbox-health" 2>&1 || [ $? -eq 75 ] || cat "$HOME/.mutbox-health"

A worker installed before the Node smoke job makes this exit 2 on every run until `mutbox/install-worker.sh` is run on it
again: reinstall the workers before you move the `mutbox` that cron runs.

Only exit 75 is passed over: a failed check (1) and a check that could not be made or a `health` that could not run (2)
still mail. A box that is busy on every run for longer than your longest job is stuck; 75 alone will not tell you, so look
at the file now and then or count the 75s. The smoke job takes the box's one job slot for the few seconds it runs, so a
`mutbox run` arriving in that moment sees a busy box and moves to its next one (or runs locally).

### What the box is asked

Two more requests are accepted by the forced command, each one whole word with nothing before or after it, so no path, flag
or number of the caller's reaches either; `mutbox-ssh` refuses any other spelling with exit 126. Each is the transport
with its last word, `worker`, replaced.

| Request | What the box does |
|---|---|
| `ssh NAME worker-commit` | Runs `mutbox worker-commit`: prints the commit `install-worker.sh` recorded in `/opt/mutbox/commit`, or nothing. `mutate-job where` asks it of the box it names and reports a difference from its own commit in `"boxVersion"`. |
| `ssh NAME worker-health` | Runs `mutbox worker-health`: reads the box's own settings, `jobs/`, `/proc` and `/proc/locks`, prints one JSON line, and creates, locks, removes and signals nothing. |
| `ssh NAME worker-smoke` | Runs `mutbox worker-smoke`: one job like `worker`'s, on a fixture built into the box's own copy of `mutbox`. It reads nothing from the caller, not even stdin, so the tree, the batch and the test command are the box's; a stream sent with it is ignored and its command never runs. It takes the box's lock (a busy box answers 75), runs under the box's own limit of 120 s with no rerun, and skips both clean-ups a normal job starts with, the 24-hour rule and the size budget, so it removes nobody's job folder. When it ends, with a verdict, an error or because `health` gave up on it, it kills what it left running from its own folder and removes that folder. After that job passes it runs the Node one in a second folder inside the same job folder and prints one more line, `node-smoke: ok`, `node-smoke: fail: REASON` or `node-smoke: wrong-verdict: V`; the exit code stays the first job's, so a caller's `mutbox` from before the Node job reads the answer as it always did. |

The smoke job makes no room and asks for none: its fixture is a few KB, so it runs even on a box whose free space is under
the floor, where `worker` would refuse a job. That is deliberate. `liveness` answers "can this box run a job at all", the
`disk` check on the line above says the box is under its floor, and nothing is deleted to find out. A disk too full even
for the fixture fails the smoke job ("answered with an error"). Because the box owns the fixture, `worker-smoke` is no way
round the floor for a caller's own command.

`health` reads at most 64 KB of a report and of a smoke answer and stops a box that sends more; such a box, and one whose
report is not exactly the expected figures, is `not-run` ("could not check"), and the other boxes are still checked. Words
of the box's that `health` prints are cut to 200 characters with control characters replaced by `?`.

A job's commands run as the worker user, so a job can move its own folder away and leave a link in its place. When a job
ends, `worker` and `worker-smoke` clean up only if the path is still the folder they made (not a link; same device and
inode as when it was made); otherwise they remove and kill nothing and say so on stderr. A link found in `jobs/` by a
later job's clean-up is removed as a link and never followed.

A worker installed before `health` existed refuses both requests ("answered with an error: exit 126"); run
`mutbox/install-worker.sh` on it again.

### What the stale count misses

A process is counted when it belongs to the worker user and its working directory or executable is in a job folder whose
job is over: the folder is gone, or has no `.running` file, or no job is running on the box at all. That last rule is read
from the box lock (a running job holds it; `/proc/locks` says so without touching it), so the `.running` file a killed
worker left behind hides nothing once the box is idle. The age is from the process's start time. Not counted:

- A process the kernel lists as root's although the worker user started it: one that is not dumpable or changed its uid.
- A process that moved out: a daemon with its working directory at `/` and a system executable (`node`, `python3`), even
  if it was started from a job folder, and one that only holds a file open there.
- A killed worker's leftovers while another job is running: they share the box with a real job, and are counted as soon as
  it ends. If `/proc/locks` cannot be read, the lock is taken as held and this is the rule all the time.

So a count of 0 does not prove the box is clean; `ps -u mutbox` on the box does.

## Removing a worker

    sudo EGRESS=off mutbox/install-worker.sh      # only if EGRESS was used: the rule names a uid, and would apply to its next owner
    sudo rm /etc/ssh/sshd_config.d/50-mutbox.conf /etc/ssh/mutbox_authorized_keys
    sudo sshd -t && sudo systemctl reload ssh
    sudo rm /etc/systemd/system/user-"$(id -u mutbox)".slice.d/50-mutbox.conf
    sudo systemctl daemon-reload
    sudo userdel -r mutbox
    sudo rm -r /opt/mutbox /var/lib/mutbox
