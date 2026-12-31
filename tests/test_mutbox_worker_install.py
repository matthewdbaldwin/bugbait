"""Tests for a mutation box worker's install: bin/mutbox-ssh, the forced command behind the worker key, and
mutbox/install-worker.sh, which sets up the worker user, /opt/mutbox, the state directory, the memory cap and the key,
refuses a uid another service's processes run under, and can restrict where the worker connects (EGRESS).
Dry runs only: the real install needs root on the box, and a person runs it (docs/remote-workers.md)."""
import os
import re
import shutil
import subprocess
import sys
import tempfile
import unittest
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))  # git_scrub, beside this file
import git_scrub  # noqa: E402
git_scrub.scrub()  # an inherited GIT_DIR would send this module's git into that repo

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
FORCED = os.path.join(ROOT, "bin", "mutbox-ssh")
INSTALL = os.path.join(ROOT, "mutbox", "install-worker.sh")


class ForcedCommand(unittest.TestCase):
    """mutbox-ssh runs `mutbox worker [--shards N] [--timeout S]` from its own directory, and nothing else."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        shutil.copy(FORCED, os.path.join(self.tmp.name, "mutbox-ssh"))
        self.log = os.path.join(self.tmp.name, "argv.log")
        fake = os.path.join(self.tmp.name, "mutbox")      # a Python stand-in: mutbox-ssh runs it with `python3 -I`
        with open(fake, "w") as fh:
            fh.write(f"import sys\nopen({self.log!r}, 'w').write(' '.join(sys.argv[1:]) + ' isolated=%d' % sys.flags.isolated)\n"
                     "sys.exit(7)\n")

    def forced(self, original):
        env = {k: v for k, v in os.environ.items() if k != "SSH_ORIGINAL_COMMAND"}
        if original is not None:
            env["SSH_ORIGINAL_COMMAND"] = original
        return subprocess.run([sys.executable, os.path.join(self.tmp.name, "mutbox-ssh")], env=env, capture_output=True,
                              text=True, timeout=30)

    def argv(self):
        with open(self.log) as fh:
            words = fh.read().split()
        self.assertEqual(words[-1], "isolated=1")      # -I: no user site-packages (.pth) and no PYTHON* variables
        return words[:-1]

    def test_it_runs_isolated_itself(self):
        with open(FORCED) as fh:
            self.assertEqual(fh.readline().strip(), "#!/usr/bin/python3 -I")

    def test_the_allowed_requests_reach_the_worker_beside_it(self):
        for original, want in (("worker", ["worker"]), ("worker --shards 3", ["worker", "--shards", "3"]),
                               ("worker --timeout 600", ["worker", "--timeout", "600"]),
                               ("worker --shards 2 --timeout 45", ["worker", "--shards", "2", "--timeout", "45"])):
            r = self.forced(original)
            self.assertEqual(r.returncode, 7, (original, r.stderr))      # the worker's own exit comes back
            self.assertEqual(self.argv(), want, original)

    def test_anything_else_is_refused_with_126_and_runs_nothing(self):
        for original in (None, "", "bash", "worker; id", "worker --shards 3 --timeout 6 x", "run b.json",
                         "worker --timeout 1.5", "worker --shards 100", "worker --timeout 600 --shards 2"):
            r = self.forced(original)
            self.assertEqual(r.returncode, 126, original)
            self.assertIn("only `worker [--shards N] [--timeout S]`", r.stderr)
            self.assertFalse(os.path.exists(self.log), original)

    def test_the_health_requests_are_two_fixed_words_with_nothing_after_them(self):
        for word in ("worker-commit", "worker-health", "worker-smoke"):
            r = self.forced(word)
            self.assertEqual(r.returncode, 7, r.stderr)
            self.assertEqual(self.argv(), [word])
            os.unlink(self.log)
            for original in (f"{word} x", f"{word} --json", f"{word} --shards 2", f"{word} --timeout 5", f"{word} ", f" {word}",
                             f"{word}\n", f"\n{word}", f"{word};id", f"{word} /etc", word[7:], word.replace("-", " "),
                             word + "y", word.upper(), f"worker --shards 2 {word}", f"{word} worker", "worker-health worker-smoke",
                             "worker-", "worker-run"):
                r = self.forced(original)
                self.assertEqual(r.returncode, 126, repr(original))
                self.assertIn("`worker-health` or `worker-smoke` is allowed", r.stderr)
                self.assertFalse(os.path.exists(self.log), repr(original))

    def test_only_ascii_digits_are_numbers(self):
        for original in ("worker --shards \u0663", "worker --timeout \u0666\u0660", "worker --shards 1\u0663",
                         "worker --shards \uff13 --timeout 5"):
            r = self.forced(original)
            self.assertEqual(r.returncode, 126, ascii(original))
            self.assertFalse(os.path.exists(self.log), ascii(original))


class WorkerCommit(unittest.TestCase):
    """`mutbox worker-commit`: the commit install-worker.sh wrote beside it, or nothing."""

    def answer(self, recorded):
        with tempfile.TemporaryDirectory() as d:
            shutil.copy(os.path.join(ROOT, "bin", "mutbox"), os.path.join(d, "mutbox"))
            if recorded is not None:
                with open(os.path.join(d, "commit"), "w") as fh:
                    fh.write(recorded)
            r = subprocess.run([sys.executable, "-I", os.path.join(d, "mutbox"), "worker-commit"], capture_output=True,
                               text=True, timeout=60)
            self.assertEqual(r.returncode, 0, r.stderr)
            return r.stdout

    def test_it_prints_the_recorded_commit(self):
        self.assertEqual(self.answer("a" * 40 + "\n"), "a" * 40 + "\n")

    def test_no_record_or_one_that_is_no_commit_prints_nothing(self):
        for recorded in (None, "", "main\n", "a" * 41):
            self.assertEqual(self.answer(recorded), "", recorded)


class Installer(unittest.TestCase):
    def run_install(self, **env):
        e = {**os.environ, "DRY_RUN": "1", **env}
        return subprocess.run(["bash", INSTALL], capture_output=True, text=True, env=e, timeout=60)

    def test_it_records_the_commit_it_installs_from(self):
        head = subprocess.run(["git", "-C", ROOT, "rev-parse", "HEAD"], capture_output=True, text=True, check=True).stdout.strip()
        r = self.run_install(BUGBAIT_COMMIT="")
        self.assertIn(f"+ write /opt/mutbox/commit: {head}\n", r.stdout)
        r = self.run_install(BUGBAIT_COMMIT="b" * 40)
        self.assertIn(f"+ write /opt/mutbox/commit: {'b' * 40}\n", r.stdout)

    def test_a_copy_with_no_commit_to_record_removes_an_older_record(self):
        with tempfile.TemporaryDirectory() as d:
            for sub in ("bin", "bugbait", "mutbox"):
                shutil.copytree(os.path.join(ROOT, sub), os.path.join(d, sub), ignore=shutil.ignore_patterns("__pycache__"))
            r = subprocess.run(["bash", os.path.join(d, "mutbox", "install-worker.sh")], capture_output=True, text=True,
                               env={**os.environ, "DRY_RUN": "1", "BUGBAIT_COMMIT": ""}, timeout=60)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("+ rm -f /opt/mutbox/commit\n", r.stdout)
        self.assertNotIn("+ write /opt/mutbox/commit", r.stdout)

    def dry_run_from_a_copy(self, prepare):
        """A dry run from a copy of the files inside another git repo, after PREPARE(copy): git run there finds that repo."""
        with tempfile.TemporaryDirectory() as d:
            subprocess.run(["git", "init", "-q", d], check=True)
            subprocess.run(["git", "-C", d, "-c", "user.name=t", "-c", "user.email=t@example.com", "commit", "-q",
                            "--allow-empty", "-m", "around"], check=True)
            copy = os.path.join(d, "copy")
            for sub in ("bin", "bugbait", "mutbox"):
                shutil.copytree(os.path.join(ROOT, sub), os.path.join(copy, sub), ignore=shutil.ignore_patterns("__pycache__"))
            prepare(copy)
            r = subprocess.run(["bash", os.path.join(copy, "mutbox", "install-worker.sh")], capture_output=True, text=True,
                               env={**os.environ, "DRY_RUN": "1", "BUGBAIT_COMMIT": ""}, timeout=60)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("+ rm -f /opt/mutbox/commit\n", r.stdout)
        self.assertNotIn("+ write /opt/mutbox/commit", r.stdout)
        return r.stdout

    def test_a_copy_inside_another_repo_does_not_record_that_repos_commit(self):
        self.assertIn("(not a checkout)", self.dry_run_from_a_copy(lambda copy: None))

    def test_a_checkout_git_will_not_read_is_said_so(self):
        def broken(copy):
            with open(os.path.join(copy, ".git"), "w") as fh:
                fh.write("gitdir: /nonexistent\n")
        out = self.dry_run_from_a_copy(broken)
        self.assertIn("git could not read HEAD", out)
        self.assertNotIn("not a checkout", out)

    def test_a_checkout_with_no_commit_yet_records_nothing(self):
        out = self.dry_run_from_a_copy(lambda copy: subprocess.run(["git", "init", "-q", copy], check=True))
        self.assertIn("git could not read HEAD", out)

    def test_the_record_is_written_readable_by_the_worker(self):
        """The real run needs root, so its function is run by itself on a folder of the test's."""
        with open(INSTALL) as fh:
            found = re.search(r"^record_commit\(\) \{\n.*?^\}\n", fh.read(), re.M | re.S)
        self.assertIsNotNone(found)
        with tempfile.TemporaryDirectory() as d:
            r = subprocess.run(["bash", "-euc", f'umask 077; DRY=0; OPT="$1"; HERE=/x; COMMIT="$2"\n{found[0]}record_commit', "-",
                                d, "c" * 40], capture_output=True, text=True, timeout=60)
            self.assertEqual(r.returncode, 0, r.stderr)
            path = os.path.join(d, "commit")
            with open(path) as fh:
                self.assertEqual(fh.read(), "c" * 40 + "\n")
            self.assertEqual(os.stat(path).st_mode & 0o777, 0o644)
        with open(INSTALL) as fh:
            self.assertRegex(fh.read(), r"(?m)^record_commit$")

    def test_a_commit_that_is_not_one_is_refused_before_anything_changes(self):
        r = self.run_install(BUGBAIT_COMMIT="main")
        self.assertEqual(r.returncode, 2)
        self.assertIn("BUGBAIT_COMMIT", r.stderr)
        self.assertNotIn("+ ", r.stdout)

    def test_it_parses(self):
        self.assertEqual(subprocess.run(["bash", "-n", INSTALL], capture_output=True).returncode, 0)

    def test_the_default_cap_is_three_gigabytes_on_the_worker_users_slice(self):
        r = self.run_install()
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("user-1001.slice.d/50-mutbox.conf: MemoryMax=3G", r.stdout)

    def test_the_cap_can_be_set(self):
        r = self.run_install(MEMORY_MAX="4G")
        self.assertIn("MemoryMax=4G", r.stdout)
        self.assertNotIn("MemoryMax=3G", r.stdout)

    def test_a_dedicated_user_with_no_sudo_and_the_tools_root_owned(self):
        out = self.run_install().stdout
        self.assertIn("+ useradd --create-home --shell /bin/sh mutbox", out)
        self.assertNotIn("sudoers", out)      # no sudo rule and no group of anyone else's
        self.assertNotIn("usermod", out)
        for tool in ("mutbox", "mutate", "mutbox-ssh"):
            self.assertIn(f"+ install -o root -g root -m 755 {os.path.join(ROOT, 'bin', tool)} /opt/mutbox/{tool}", out)
        self.assertIn("+ install -d -o root -g root -m 755 /opt/mutbox /opt/mutbox/bugbait", out)
        for module in ("__init__.py", "limits.py"):
            self.assertIn(f"+ install -o root -g root -m 644 {os.path.join(ROOT, 'bugbait', module)} /opt/mutbox/bugbait/{module}", out)
        self.assertIn("+ install -d -o mutbox -g mutbox -m 755 /var/lib/mutbox", out)

    def test_modules_from_an_earlier_install_are_removed_before_the_new_ones_go_in(self):
        out = self.run_install().stdout
        self.assertIn("+ rm -f /opt/mutbox/bugbait/*.py\n", out)
        self.assertLess(out.index("+ rm -f /opt/mutbox/bugbait/*.py"), out.index("/opt/mutbox/bugbait/__init__.py"))

    def test_the_installed_worker_tools_find_the_package_under_python_isolated(self):
        # do what the dry run says it would do, into a throwaway /opt/mutbox, then run that mutate as `mutbox worker` does
        out = self.run_install().stdout
        with tempfile.TemporaryDirectory() as d:
            opt = os.path.join(d, "opt", "mutbox")
            for line in out.splitlines():
                words = line.split()
                if words[:2] != ["+", "install"] or not words[-1].startswith("/opt/mutbox"):
                    continue
                if "-d" in words:
                    for w in words:
                        if w.startswith("/opt/mutbox"):
                            os.makedirs(os.path.join(d, w[1:]), exist_ok=True)
                else:
                    shutil.copy(words[-2], os.path.join(d, words[-1][1:]))
            with open(os.path.join(d, "code.txt"), "w") as fh:
                fh.write("alpha\n")
            with open(os.path.join(d, "b.json"), "w") as fh:
                fh.write('[{"file": "code.txt", "old": "alpha", "new": "beta", "cmd": "pytest"}]')
            r = subprocess.run([sys.executable, "-I", "-B", os.path.join(opt, "mutate"), "--check", "b.json", "--limits"],
                               cwd=d, capture_output=True, text=True, timeout=60, stdin=subprocess.DEVNULL)
        self.assertIn("runs the full suite", r.stdout, r.stderr)

    def test_a_key_is_forced_to_the_worker_command_and_restricted(self):
        with tempfile.NamedTemporaryFile("w", suffix=".pub") as fh:
            fh.write("ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIExampleKeyOnlyForTests caller\n")
            fh.flush()
            out = self.run_install(PUBKEY=fh.name).stdout
        self.assertIn('restrict,command="/opt/mutbox/mutbox-ssh" ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIExampleKeyOnlyForTests '
                      'mutbox-worker forced-command', out)

    def test_a_pubkey_file_that_is_not_one_key_is_refused(self):
        with tempfile.NamedTemporaryFile("w", suffix=".pub") as fh:
            fh.write("-----BEGIN OPENSSH PRIVATE KEY-----\nabc\n")
            fh.flush()
            r = self.run_install(PUBKEY=fh.name)
        self.assertEqual(r.returncode, 2)
        self.assertIn("not one public key", r.stderr)

    def test_the_key_file_is_root_owned_and_sshd_reads_it_for_the_worker_user_only(self):
        out = self.run_install().stdout
        self.assertIn("+ install -o root -g root -m 644 /dev/null /etc/ssh/mutbox_authorized_keys", out)
        self.assertIn("+ write /etc/ssh/sshd_config.d/50-mutbox.conf: Match User mutbox / "
                      "AuthorizedKeysFile /etc/ssh/mutbox_authorized_keys / Match all", out)
        self.assertLess(out.index("+ sshd -t"), out.index("+ systemctl reload ssh"))
        self.assertNotIn(".ssh/authorized_keys", out)      # the worker's home is the suite's to write: no key there

    def test_a_key_already_there_with_other_options_is_refused_not_taken_as_done(self):
        body = "AAAAC3NzaC1lZDI1NTE5AAAAIExampleKeyOnlyForTests"
        with tempfile.TemporaryDirectory() as d:
            pub, ak = os.path.join(d, "k.pub"), os.path.join(d, "ak")
            with open(pub, "w") as fh:
                fh.write(f"ssh-ed25519 {body} caller\n")
            with open(ak, "w") as fh:
                fh.write(f"ssh-ed25519 {body} mutbox-worker forced-command\n")      # no restrict, no command=
            r = self.run_install(PUBKEY=pub, MUTBOX_AUTHORIZED_KEYS=ak)
            self.assertEqual(r.returncode, 2, r.stdout + r.stderr)
            self.assertIn(f"{ak} already holds this key with other options", r.stderr)
            with open(ak, "w") as fh:
                fh.write(f'restrict,command="/opt/mutbox/mutbox-ssh" ssh-ed25519 {body} mutbox-worker forced-command\n')
            r = self.run_install(PUBKEY=pub, MUTBOX_AUTHORIZED_KEYS=ak)
            self.assertEqual(r.returncode, 0, r.stderr)
            self.assertIn("key already there", r.stdout)
            self.assertNotIn("+ append", r.stdout)

    def sshd_check(self, sshd_output_line):
        """Run the installer's own `sshd -T` check, lifted from the script, against a stub sshd that prints
        sshd_output_line and then more than a pipe holds (under pipefail, `grep -q` made that exit 141)."""
        with open(INSTALL) as fh:
            lines = fh.read().splitlines()
        start = next(i for i, line in enumerate(lines) if line.lstrip().startswith("sshd -T -C"))
        check = "\n".join(lines[start:start + 2])
        with tempfile.TemporaryDirectory() as d:
            stub = os.path.join(d, "sshd")
            with open(stub, "w") as fh:
                fh.write(f"#!/bin/sh\necho '{sshd_output_line}'\nexec seq 1 100000\n")
            os.chmod(stub, 0o755)
            script = ('set -euo pipefail\ndie() { echo "$*" >&2; exit 2; }\n'
                      'A=mutbox AK=/etc/ssh/keys DROPIN_SSHD=x\n' + check)
            return subprocess.run(["bash", "-c", script], capture_output=True, text=True, timeout=60,
                                  env={**os.environ, "PATH": d + os.pathsep + os.environ["PATH"]})

    def test_the_sshd_check_passes_when_the_match_is_followed_by_more_output(self):
        r = self.sshd_check("authorizedkeysfile /etc/ssh/keys")
        self.assertEqual(r.returncode, 0, r.stderr)

    def test_the_sshd_check_still_dies_when_sshd_reads_another_file(self):
        r = self.sshd_check("authorizedkeysfile .ssh/authorized_keys")
        self.assertEqual(r.returncode, 2, r.stderr)
        self.assertIn("sshd does not read /etc/ssh/keys for mutbox", r.stderr)

    def test_the_sshd_check_dies_when_sshd_also_reads_the_workers_own_key_file(self):
        r = self.sshd_check("authorizedkeysfile /etc/ssh/keys .ssh/authorized_keys")
        self.assertEqual(r.returncode, 2, r.stderr)

    # --- a uid shared with another service's processes (a container whose image runs as the same number) ---

    def fake_proc(self, d, entries):
        """A /proc stand-in: entries are (pid, uid, cgroup line, cmdline words)."""
        for pid, uid, cgroup, cmd in entries:
            os.makedirs(os.path.join(d, str(pid)))
            with open(os.path.join(d, str(pid), "status"), "w") as fh:
                fh.write(f"Name:\tx\nUid:\t{uid}\t{uid}\t{uid}\t{uid}\nGid:\t0\t0\t0\t0\n")
            with open(os.path.join(d, str(pid), "cgroup"), "w") as fh:
                fh.write(cgroup + "\n")
            with open(os.path.join(d, str(pid), "cmdline"), "w") as fh:
                fh.write("\0".join(cmd) + "\0")
        os.makedirs(os.path.join(d, "self"))      # not a pid: skipped

    def test_a_uid_that_a_container_process_also_runs_under_is_refused_before_anything_is_installed(self):
        with tempfile.TemporaryDirectory() as d:
            self.fake_proc(d, [(1934, 1001, "0::/system.slice/docker-057f.scope", ["/opt/app/bin/python", "serve", "run"]),
                               (77, 1001, "0::/user.slice/user-1001.slice/session-4.scope", ["mutbox", "worker"]),
                               (80, 1000, "0::/system.slice/docker-aaaa.scope", ["other"])])
            r = self.run_install(MUTBOX_PROC=d, MUTBOX_UID="1001")
        self.assertEqual(r.returncode, 2, r.stdout + r.stderr)
        self.assertIn("install-worker: uid 1001 (mutbox) is also the uid of 1 process outside the worker's own slice "
                      "(pid 1934: /opt/app/bin/python serve run)", r.stderr)
        self.assertIn("could signal", r.stderr)
        self.assertNotIn("pid 77", r.stderr)      # the worker's own session is its own
        self.assertNotIn("pid 80", r.stderr)      # another uid
        self.assertNotIn("/opt/mutbox", r.stdout)      # nothing after the user step ran

    def test_a_uid_only_the_workers_own_slice_uses_is_fine(self):
        with tempfile.TemporaryDirectory() as d:
            self.fake_proc(d, [(77, 1001, "0::/user.slice/user-1001.slice/user@1001.service/init.scope", ["systemd", "--user"]),
                               (1934, 2001, "0::/system.slice/docker-057f.scope", ["serve"]),
                               (90, 10010, "0::/system.slice/x.service", ["uid-with-the-same-prefix"])])
            r = self.run_install(MUTBOX_PROC=d, MUTBOX_UID="1001")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("mutbox ready", r.stdout)

    def test_a_saved_uid_counts_and_two_processes_are_counted_as_two(self):
        with tempfile.TemporaryDirectory() as d:
            self.fake_proc(d, [(5, 1001, "0::/system.slice/docker-a.scope", ["first"]),
                               (6, 1001, "0::/system.slice/cron.service", ["second"])])
            with open(os.path.join(d, "6", "status"), "w") as fh:      # real 0, effective 0, saved 1001: kill(2) matches it
                fh.write("Uid:\t0\t0\t1001\t0\n")
            r = self.run_install(MUTBOX_PROC=d, MUTBOX_UID="1001")
        self.assertEqual(r.returncode, 2, r.stdout + r.stderr)
        self.assertIn("is also the uid of 2 processes outside the worker's own slice (pid 5: first)", r.stderr)

    def lifted(self, first, last):
        """The script's lines from the one that starts with `first` to the next that is exactly `last`."""
        with open(INSTALL) as fh:
            lines = fh.read().splitlines()
        start = next(i for i, line in enumerate(lines) if line.startswith(first))
        end = next(i for i in range(start, len(lines)) if lines[i] == last)
        return "\n".join(lines[start:end + 1])

    def bash(self, script, path_dir=None):
        env = {**os.environ, "PATH": path_dir + os.pathsep + os.environ["PATH"]} if path_dir else dict(os.environ)
        return subprocess.run(["bash", "-c", 'set -euo pipefail\ndie() { echo "$*" >&2; exit 2; }\n' + script],
                              capture_output=True, text=True, timeout=60, env=env)

    def test_the_dry_run_says_a_cap_on_another_uids_slice_goes(self):
        out = self.run_install(MUTBOX_UID="2600").stdout
        self.assertIn("+ remove 50-mutbox.conf from every /etc/systemd/system/user-*.slice.d but user-2600.slice.d", out)

    def test_a_cap_left_on_another_uids_slice_is_removed_and_nothing_else_is(self):
        loop = self.lifted('  for old in "$SYSTEMD"/user-*.slice.d/50-mutbox.conf; do', "  done")
        with tempfile.TemporaryDirectory() as d:
            for uid, name in ((1001, "50-mutbox.conf"), (2600, "50-mutbox.conf"), (1000, "50-mutbox.conf"), (1000, "10-other.conf"),
                              (1002, "10-other.conf")):
                os.makedirs(os.path.join(d, f"user-{uid}.slice.d"), exist_ok=True)
                open(os.path.join(d, f"user-{uid}.slice.d", name), "w").close()
            r = self.bash(f'SYSTEMD={d}\nDROPIN="$SYSTEMD/user-2600.slice.d/50-mutbox.conf"\n{loop}')
            self.assertEqual(r.returncode, 0, r.stderr)
            left = sorted(os.path.join(os.path.basename(root), f) for root, _, files in os.walk(d) for f in files)
            self.assertEqual(left, ["user-1000.slice.d/10-other.conf", "user-1002.slice.d/10-other.conf",
                                    "user-2600.slice.d/50-mutbox.conf"])
            self.assertFalse(os.path.exists(os.path.join(d, "user-1001.slice.d")))      # an emptied directory goes too
            self.assertTrue(os.path.isdir(os.path.join(d, "user-1000.slice.d")))

    def test_subordinate_ranges_are_found_by_name_or_by_uid_and_no_one_elses(self):
        fn = self.lifted("subid_ranges() {", "}")
        with tempfile.TemporaryDirectory() as d:
            f = os.path.join(d, "subuid")
            with open(f, "w") as fh:
                fh.write("ubuntu:100000:65536\nmutbox:165536:65536\n2600:300000:10\nmutbox2:400000:5\n26000:500000:5\n")
            r = self.bash(f"{fn}\nsubid_ranges {f} mutbox 2600\necho --\nsubid_ranges {d}/missing mutbox 2600\necho end")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(r.stdout, "165536-231071\n300000-300009\n--\nend\n")

    # --- EGRESS: what the worker user may connect to ---

    def test_with_no_egress_setting_no_rule_is_written(self):
        out = self.run_install().stdout
        self.assertNotIn("nft", out)
        self.assertNotIn("mutbox-egress", out)
        self.assertIn("egress: not restricted", out)

    def rules(self, out):
        lines = out.splitlines()
        start = next(i for i, line in enumerate(lines) if line.startswith("+ write ") and line.endswith("egress.nft:"))
        body = []
        for line in lines[start + 1:]:
            if not line.startswith("    "):
                break
            body.append(line.strip())
        return body

    def test_no_private_rejects_private_ranges_for_the_worker_uid_only_and_leaves_loopback_and_the_internet(self):
        r = self.run_install(EGRESS="no-private", MUTBOX_UID="2600")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(self.rules(r.stdout), [
            "table inet mutbox_egress",
            "delete table inet mutbox_egress",
            "table inet mutbox_egress {",
            "chain worker {",
            "ip daddr 127.0.0.0/8 accept",
            "ip6 daddr ::1 accept",
            # TCP gets a reset, so a suite's connection fails at once and does not hang until its own timeout
            "ip daddr { 0.0.0.0/8, 10.0.0.0/8, 100.64.0.0/10, 168.63.129.16, 169.254.0.0/16, 172.16.0.0/12, 192.0.0.0/24, 192.168.0.0/16, 198.18.0.0/15, 224.0.0.0/4, 240.0.0.0/4 } meta l4proto tcp reject with tcp reset",
            "ip daddr { 0.0.0.0/8, 10.0.0.0/8, 100.64.0.0/10, 168.63.129.16, 169.254.0.0/16, 172.16.0.0/12, 192.0.0.0/24, 192.168.0.0/16, 198.18.0.0/15, 224.0.0.0/4, 240.0.0.0/4 } reject",
            "ip6 daddr { fc00::/7, fe80::/10, ff00::/8 } meta l4proto tcp reject with tcp reset",
            "ip6 daddr { fc00::/7, fe80::/10, ff00::/8 } reject",
            "}",
            "chain output {",
            "type filter hook output priority filter; policy accept;",
            # the one rule in the hook is a positive match on the worker: a packet with no socket (the kernel's resets
            # and ping replies) matches no skuid test, and must fall to the accept policy, not into the rejects
            "meta skuid 2600 jump worker",
            "}",
            "}"])
        out = r.stdout
        self.assertIn("+ write /etc/systemd/system/mutbox-egress.service: nft -f /etc/mutbox/egress.nft at boot, before ssh", out)
        # nftables.service flushes every table when it starts, reloads or stops: it loads this one again itself, and a
        # failure there must not leave the box's own firewall unit failed (the "-")
        nft = shutil.which("nft") or "/usr/sbin/nft"
        lines = out.splitlines()
        at = lines.index("+ write /etc/systemd/system/nftables.service.d/50-mutbox-egress.conf:")
        self.assertEqual([line.strip() for line in lines[at + 2:at + 6]], [
            "[Service]",
            f"ExecStartPost=-{nft} -f /etc/mutbox/egress.nft",
            f"ExecReload=-{nft} -f /etc/mutbox/egress.nft",
            f"ExecStopPost=-{nft} -f /etc/mutbox/egress.nft",
        ])
        self.assertIn("+ systemctl enable mutbox-egress.service", out)
        self.assertIn("+ systemctl restart mutbox-egress.service", out)
        self.assertTrue(out.rstrip().endswith("egress: no-private"), out[-200:])
        self.assertIn("+ remove mutbox's subordinate uid and gid ranges (/etc/subuid, /etc/subgid)", out)
        self.assertLess(out.index("+ nft -c -f /etc/mutbox/egress.nft.new"), out.index("+ write /etc/mutbox/egress.nft:"))
        # the rule is in place before a key can log in as the worker
        self.assertLess(out.index("+ systemctl restart mutbox-egress.service"), out.index("+ sshd -t"))

    def test_local_ports_are_closed_on_every_address_of_the_box_ahead_of_the_loopback_accept(self):
        r = self.run_install(EGRESS="no-private", EGRESS_DENY_LOCAL_PORTS="8080,8081")
        self.assertEqual(r.returncode, 0, r.stderr)
        rules = self.rules(r.stdout)
        # fib ... local, not 127.0.0.0/8: a port published on 0.0.0.0 answers on the box's public address too
        closed = "fib daddr type local tcp dport { 8080, 8081 } reject with tcp reset"
        self.assertEqual(rules[:2], ["# local ports closed: 8080,8081", "table inet mutbox_egress"])
        self.assertEqual(rules.index("chain worker {") + 1, rules.index(closed))
        self.assertLess(rules.index(closed), rules.index("ip daddr 127.0.0.0/8 accept"))
        self.assertEqual([line for line in rules if "skuid" in line], ["meta skuid 1001 jump worker"])
        self.assertTrue(r.stdout.rstrip().endswith("egress: no-private, local ports 8080,8081 closed"), r.stdout[-200:])

    def test_with_no_setting_an_installed_rule_is_kept_with_its_ports_for_the_uid_the_worker_has_now(self):
        with tempfile.TemporaryDirectory() as d:
            rules_file = os.path.join(d, "egress.nft")
            first = self.run_install(EGRESS="no-private", EGRESS_DENY_LOCAL_PORTS="8080,8081", MUTBOX_UID="1001")
            with open(rules_file, "w") as fh:
                fh.write("\n".join(self.rules(first.stdout)) + "\n")
            r = self.run_install(MUTBOX_UID="2600", MUTBOX_EGRESS_RULES=rules_file)      # the uid moved, no EGRESS given
            self.assertEqual(r.returncode, 0, r.stderr)
            rules = self.rules(r.stdout)
            self.assertIn("meta skuid 2600 jump worker", rules)
            self.assertIn("fib daddr type local tcp dport { 8080, 8081 } reject with tcp reset", rules)
            self.assertIn("+ systemctl restart mutbox-egress.service", r.stdout)      # loaded again, not taken on trust
            self.assertTrue(r.stdout.rstrip().endswith(f"egress: no-private, local ports 8080,8081 closed (kept from {rules_file})"))
            # one with no ports stays with none
            with open(rules_file, "w") as fh:
                fh.write("table inet mutbox_egress\n")
            r = self.run_install(MUTBOX_EGRESS_RULES=rules_file)
            self.assertNotIn("dport", r.stdout)
            self.assertTrue(r.stdout.rstrip().endswith(f"egress: no-private (kept from {rules_file})"))
            # one that closes ports and does not say which is refused: rewriting it would open them
            with open(rules_file, "w") as fh:
                fh.write("table inet mutbox_egress {\n fib daddr type local tcp dport { 8080 } reject with tcp reset\n}\n")
            r = self.run_install(MUTBOX_EGRESS_RULES=rules_file)
            self.assertEqual(r.returncode, 2, r.stdout)
            self.assertEqual(r.stdout, "")
            self.assertIn(f"{rules_file} closes ports and has no '# local ports closed: ' line: run again with "
                          "EGRESS=no-private and EGRESS_DENY_LOCAL_PORTS", r.stderr)
            # a ports line someone edited into something else is refused, and named
            with open(rules_file, "w") as fh:
                fh.write("# local ports closed: 8080 }; flush ruleset\n")
            r = self.run_install(MUTBOX_EGRESS_RULES=rules_file)
            self.assertEqual(r.returncode, 2, r.stdout)
            self.assertIn("EGRESS_DENY_LOCAL_PORTS is not ports with commas between (8080,8081): 8080 }; flush ruleset", r.stderr)
            self.assertEqual(r.stdout, "")
            # EGRESS=off is still off
            r = self.run_install(EGRESS="off", MUTBOX_EGRESS_RULES=rules_file)
            self.assertTrue(r.stdout.rstrip().endswith("egress: not restricted"))

    def test_the_dry_run_of_egress_off_takes_the_unit_the_rules_and_the_table_away(self):
        r = self.run_install(EGRESS="off")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("+ systemctl disable --now mutbox-egress.service", r.stdout)
        self.assertIn("+ rm -f /etc/systemd/system/mutbox-egress.service /etc/mutbox/egress.nft "
                      "/etc/systemd/system/nftables.service.d/50-mutbox-egress.conf\n", r.stdout)
        self.assertIn("+ nft delete table inet mutbox_egress", r.stdout)
        self.assertNotIn("+ write /etc/mutbox/egress.nft", r.stdout)
        self.assertIn("egress: not restricted", r.stdout)

    def test_a_bad_egress_setting_changes_nothing(self):
        for env, want in (({"EGRESS": "strict"}, "EGRESS is strict: use no-private or off"),
                          ({"EGRESS": "no-private", "EGRESS_DENY_LOCAL_PORTS": "8080;flush ruleset"},
                           "EGRESS_DENY_LOCAL_PORTS is not ports with commas between (8080,8081)"),
                          ({"EGRESS": "no-private", "EGRESS_DENY_LOCAL_PORTS": "8080,"}, "EGRESS_DENY_LOCAL_PORTS is not ports"),
                          ({"EGRESS": "no-private", "EGRESS_DENY_LOCAL_PORTS": "70000"}, "EGRESS_DENY_LOCAL_PORTS is not ports"),
                          ({"EGRESS": "no-private", "EGRESS_DENY_LOCAL_PORTS": "8080,0"}, "EGRESS_DENY_LOCAL_PORTS is not ports"),
                          # nft reads a leading zero as octal: 0022 would close port 18
                          ({"EGRESS": "no-private", "EGRESS_DENY_LOCAL_PORTS": "0022"}, "EGRESS_DENY_LOCAL_PORTS is not ports"),
                          ({"EGRESS": "no-private", "EGRESS_DENY_LOCAL_PORTS": "65536"}, "EGRESS_DENY_LOCAL_PORTS is not ports"),
                          ({"EGRESS_DENY_LOCAL_PORTS": "8080"}, "EGRESS_DENY_LOCAL_PORTS needs EGRESS=no-private"),
                          ({"EGRESS": "off", "EGRESS_DENY_LOCAL_PORTS": "8080"}, "EGRESS_DENY_LOCAL_PORTS needs EGRESS=no-private")):
            r = self.run_install(**env)
            self.assertEqual(r.returncode, 2, (env, r.stdout))
            self.assertIn(want, r.stderr)
            self.assertEqual(r.stdout, "", env)

    def test_the_rule_check_dies_when_the_loaded_table_names_another_uid(self):
        with open(INSTALL) as fh:
            lines = fh.read().splitlines()
        start = next(i for i, line in enumerate(lines) if line.lstrip().startswith('"$NFT" list table $EGRESS_TABLE 2>/dev/null | grep'))
        check = "\n".join(lines[start:start + 2])
        for loaded, code in (("meta skuid 2600 jump worker", 0), ("meta skuid 1001 jump worker", 2), ("meta skuid != 2600 accept", 2),
                             ("", 2)):
            with tempfile.TemporaryDirectory() as d:
                stub = os.path.join(d, "nft")
                with open(stub, "w") as fh:
                    fh.write(f"#!/bin/sh\necho 'table inet mutbox_egress {{'\necho '  {loaded}'\nexec seq 1 100000\n")
                os.chmod(stub, 0o755)
                r = self.bash('UID_N=2600 A=mutbox NFT=nft EGRESS_TABLE="inet mutbox_egress"\n'
                              'JUMP="meta skuid $UID_N jump worker"\n' + check, path_dir=d)
            self.assertEqual(r.returncode, code, (loaded, r.stderr))
            if code:
                self.assertIn("the egress rule is not loaded for uid 2600", r.stderr)

    def test_with_no_key_it_says_none_was_added(self):
        out = self.run_install().stdout
        self.assertIn("no PUBKEY: no key added", out)
        self.assertNotIn("command=", out)


if __name__ == "__main__":
    unittest.main()
