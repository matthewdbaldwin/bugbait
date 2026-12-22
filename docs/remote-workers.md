# Remote workers

`mutbox` runs a batch on another machine so your own stays free.

## How a run works

1. `mutbox run batch.json -- CMD` packs the working tree (tracked files with your uncommitted edits, untracked files
   git does not ignore, and `node_modules`; skip that last one with `--no-node-modules`) and the batch into one tar stream.
2. It pipes the stream to a transport command. On the other end, `mutbox worker` unpacks it, commits it to a throwaway
   repo and runs `mutate --isolate --batch` there.
3. Verdict lines and the exit code come back. Your tree is never written to.

A worker takes one job at a time and answers 75 (busy) to a second caller. When a job ends, the worker removes its
unpacked tree and scratch folder at once (the large part: a tree with `node_modules` is often most of a GB) and keeps
the small result files for 24 hours; a later run removes the folder after that. `MUTBOX_KEEP_TREE=1` keeps the tree too, for a look.

### Disk budget

Before a job unpacks, the worker keeps its `jobs/` folder inside a size budget as well as the 24-hour limit: it drops
the oldest job folders until `jobs/` plus this job's expected size fits the cap and the disk has the floor plus that size
free, so the cap holds even counting the job that is about to unpack. The worker holds the box lock while it does this, and a job keeps
that lock until it and everything it started has ended, so no job is running at that point and every folder is droppable. If even an empty `jobs/` would leave less than the floor
free, the worker refuses the job with exit 2 and a one-line problem on stderr, before "job started". `mutate-job` reads an
exit 2 with no summary as "nothing ran on the box", runs the batch locally and keeps the box's words in `boxNote`.

| Setting | Default (60 GB disk) | Meaning |
|---|---|---|
| `MUTBOX_JOBS_MAX_GB` | half the filesystem (30 GB on a 60 GB filesystem) | Cap on everything under `jobs/`. |
| `MUTBOX_MIN_FREE_GB` | 10% of the filesystem, at least 2 GB (6 GB on a 60 GB filesystem) | Free space that must stay free; below it a job is refused. |
| `MUTBOX_JOB_ESTIMATE_GB` | largest job folder, at least 1 GB | Space this job is expected to need, on top of the floor. |
| `MUTBOX_KEEP_TREE` | unset | `1` keeps a finished job's unpacked tree for the 24 hours. |

A cap below the job estimate keeps no history: every finished folder is dropped on each run. It never causes a refusal; only the floor does.

A worker killed outright (a dropped connection, SIGTERM) leaves a `.running` file in its folder. That folder is dropped
like any other by the next worker, by size or by the 24-hour rule; the marker protects nothing, it only shows the worker did not end cleanly.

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

## Try it without a second machine

    MUTBOX_TRANSPORT="env MUTBOX_STATE=/tmp/mutbox-try mutbox worker" mutbox run mutants.json -- python3 -m unittest -q test_price

Under a temporary `HOME`, add `MUTBOX_ALLOW_OTHER_HOME=1`: `mutbox` cannot tell a local transport from a remote one.

## Read this before you give a worker a key

**Whoever holds the worker key can run any code as the worker user**: the batch names the test command, and the tree is
the caller's. The forced command limits how the worker is started, not what your tests do. There is no sandbox and no
network restriction. Use a dedicated machine or VM, a dedicated user with no sudo, and no credentials on the box.

## Installing a worker

The box needs Linux with systemd and OpenSSH server, Python 3.12+ and git. From a checkout of this repo on the box:

    sudo DRY_RUN=1 mutbox/install-worker.sh                    # print what it would do
    sudo PUBKEY=/path/to/caller_key.pub mutbox/install-worker.sh

It creates the user `mutbox`, installs the tools root-owned in `/opt/mutbox`, makes `/var/lib/mutbox`, caps the user's
memory (`MEMORY_MAX`, default 3G; `CPU_QUOTA` optional), and puts your key, forced to `mutbox-ssh`, in the root-owned
`/etc/ssh/mutbox_authorized_keys`. It edits sshd's config and reloads it, so read the script first.

On the caller, add to `~/.ssh/config`:

    Host mutbox-worker
        HostName your.box.example
        User mutbox
        IdentityFile ~/.ssh/your_mutbox_key
        IdentitiesOnly yes

Check it: `ssh mutbox-worker id` should be refused with "only `worker [--shards N] [--timeout S]` is allowed".

## Removing a worker

    sudo rm /etc/ssh/sshd_config.d/50-mutbox.conf /etc/ssh/mutbox_authorized_keys
    sudo sshd -t && sudo systemctl reload ssh
    sudo rm /etc/systemd/system/user-"$(id -u mutbox)".slice.d/50-mutbox.conf
    sudo systemctl daemon-reload
    sudo userdel -r mutbox
    sudo rm -r /opt/mutbox /var/lib/mutbox
