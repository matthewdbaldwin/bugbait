"""Tests for a mutation box worker's install: bin/mutbox-ssh, the forced command behind the worker key, and
mutbox/install-worker.sh, which sets up the worker user, /opt/mutbox, the state directory, the memory cap and the key.
Dry runs only: the real install needs root on the box, and a person runs it (docs/remote-workers.md)."""
import os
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
        for word in ("worker-health", "worker-smoke"):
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


class Installer(unittest.TestCase):
    def run_install(self, **env):
        e = {**os.environ, "DRY_RUN": "1", **env}
        return subprocess.run(["bash", INSTALL], capture_output=True, text=True, env=e, timeout=60)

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
        sshd_output_line and then more than a pipe holds (#51: under pipefail, `grep -q` made that exit 141)."""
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

    def test_with_no_key_it_says_none_was_added(self):
        out = self.run_install().stdout
        self.assertIn("no PUBKEY: no key added", out)
        self.assertNotIn("command=", out)


if __name__ == "__main__":
    unittest.main()
