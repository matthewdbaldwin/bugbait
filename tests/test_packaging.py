"""pyproject.toml installs every tool in bin/ and the package they import, and an installed layout runs without the checkout.

An install puts the tools in one bin/ directory and the bugbait package in site-packages, far from each other; a checkout
keeps both under one root. InstalledLayout builds the wheel from this pyproject with setuptools, unpacks it as pip lays it
out (the wheel's .data/scripts into bin/, the rest into site-packages) and runs the tools there. It needs setuptools 77 or
newer; without it the class is skipped, unless REQUIRE_WHEEL_BUILD is set (CI sets it), when it fails instead.
"""
import ast
import importlib.metadata
import os
import re
import shutil
import subprocess
import sys
import tempfile
import tomllib
import unittest
import zipfile

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
WORKER_ONLY = {"mutbox-ssh"}        # a worker box's forced command, installed from a checkout by mutbox/install-worker.sh


def project():
    with open(os.path.join(ROOT, "pyproject.toml"), "rb") as fh:
        return tomllib.load(fh)


def tools():
    d = os.path.join(ROOT, "bin")
    return sorted(n for n in os.listdir(d) if os.access(os.path.join(d, n), os.X_OK) and n not in WORKER_ONLY)


class Pyproject(unittest.TestCase):
    def test_every_tool_in_bin_is_installed_and_nothing_else(self):
        listed = project()["tool"]["setuptools"]["script-files"]
        self.assertEqual(sorted(listed), ["bin/" + n for n in tools()])

    def test_the_package_the_tools_import_is_the_one_installed(self):
        imported = set()
        for n in tools():
            with open(os.path.join(ROOT, "bin", n), encoding="utf-8") as fh:
                for node in ast.walk(ast.parse(fh.read(), n)):
                    if isinstance(node, ast.Import):
                        imported |= {a.name.partition(".")[0] for a in node.names}
                    elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
                        imported.add(node.module.partition(".")[0])
        local = {p for p in imported if os.path.isdir(os.path.join(ROOT, p))}
        self.assertEqual(local, {"bugbait"})
        self.assertEqual(project()["tool"]["setuptools"]["packages"], ["bugbait"])

    def test_the_setuptools_floor_reads_the_license_fields_used(self):
        # license as a string (an SPDX expression) and project.license-files are PEP 639, first read by setuptools 77;
        # 68 and 76 refuse this pyproject (tried with `uv build --build-constraint`). An install that does not
        # isolate the build uses whatever setuptools is there, so the floor must say 77.
        p = project()
        self.assertIsInstance(p["project"]["license"], str)
        floor = [r for r in p["build-system"]["requires"] if r.startswith("setuptools")]
        self.assertEqual(len(floor), 1)
        m = re.fullmatch(r"setuptools>=(\d+)(?:\.\d+)*", floor[0].replace(" ", ""))
        self.assertIsNotNone(m, floor[0])
        self.assertGreaterEqual(int(m.group(1)), 77)

    def test_no_dependencies_and_the_python_the_readme_names(self):
        p = project()["project"]
        self.assertEqual(p.get("dependencies"), [])
        self.assertEqual(p["requires-python"], ">=3.12")
        with open(os.path.join(ROOT, "README.md"), encoding="utf-8") as fh:
            self.assertIn("Python 3.12 or newer", fh.read())


def _setuptools_major():
    try:
        return int(importlib.metadata.version("setuptools").split(".")[0])
    except (importlib.metadata.PackageNotFoundError, ValueError):
        return 0


class InstalledLayout(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        if _setuptools_major() < 77:
            if os.environ.get("REQUIRE_WHEEL_BUILD"):
                raise AssertionError("REQUIRE_WHEEL_BUILD is set and setuptools 77 or newer cannot be imported")
            raise unittest.SkipTest("building the wheel needs setuptools 77 or newer")
        cls.tmp = tempfile.mkdtemp()
        src, out = os.path.join(cls.tmp, "src"), os.path.join(cls.tmp, "dist")
        shutil.copytree(ROOT, src, ignore=shutil.ignore_patterns(".git", "__pycache__", "build", "dist", "*.egg-info"))
        os.makedirs(out)
        r = subprocess.run([sys.executable, "-c", "import sys; from setuptools import build_meta as b; print(b.build_wheel(sys.argv[1]))", out],
                           cwd=src, capture_output=True, text=True, timeout=300, stdin=subprocess.DEVNULL)
        if r.returncode != 0:
            shutil.rmtree(cls.tmp)
            raise AssertionError("the wheel did not build:\n" + r.stdout[-2000:] + r.stderr[-2000:])
        wheel = os.path.join(out, r.stdout.strip().splitlines()[-1])
        cls.bin, cls.site = os.path.join(cls.tmp, "venv", "bin"), os.path.join(cls.tmp, "site")
        os.makedirs(cls.bin)
        with zipfile.ZipFile(wheel) as z:
            for name in z.namelist():
                parts = name.split("/")
                if len(parts) == 3 and parts[0].endswith(".data") and parts[1] == "scripts":
                    dest = os.path.join(cls.bin, parts[2])
                elif ".data/" not in name:
                    dest = os.path.join(cls.site, *parts)
                else:
                    raise AssertionError("the wheel installs outside bin/ and site-packages: " + name)
                os.makedirs(os.path.dirname(dest), exist_ok=True)
                with z.open(name) as fh, open(dest, "wb") as w:
                    w.write(fh.read())

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls.tmp, ignore_errors=True)

    def setUp(self):
        self.env = dict(os.environ, PYTHONPATH=self.site, PYTHONDONTWRITEBYTECODE="1")

    def test_the_wheel_carries_the_licence(self):
        found = [os.path.join(d, "licenses", "LICENSE") for d in os.listdir(self.site) if d.endswith(".dist-info")]
        self.assertEqual(len(found), 1, os.listdir(self.site))
        with open(os.path.join(self.site, found[0]), encoding="utf-8") as fh, \
                open(os.path.join(ROOT, "LICENSE"), encoding="utf-8") as want:
            self.assertEqual(fh.read(), want.read())

    def test_the_wheel_installs_each_tool_and_the_package(self):
        self.assertEqual(sorted(os.listdir(self.bin)), tools())
        self.assertTrue(os.path.isfile(os.path.join(self.site, "bugbait", "module_timings.py")))

    def run_tool(self, *args, cwd=None):
        return subprocess.run([sys.executable, os.path.join(self.bin, args[0]), *args[1:]], capture_output=True, text=True,
                              env=self.env, cwd=cwd or self.tmp, timeout=120, stdin=subprocess.DEVNULL)

    def test_mutate_job_finds_its_package_in_site_packages(self):
        r = self.run_tool("mutate-job", "--help")
        self.assertEqual(r.returncode, 0, r.stderr)

    def test_without_the_package_mutate_job_says_so(self):
        self.env["PYTHONPATH"] = ""
        probe = subprocess.run([sys.executable, "-c", "import importlib.util as u; print(u.find_spec('bugbait') is not None)"],
                               env=self.env, cwd=self.tmp, capture_output=True, text=True, timeout=60)
        if probe.stdout.strip() == "True":
            self.skipTest("this interpreter already has a bugbait package installed")
        r = self.run_tool("mutate-job", "--help")
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("bugbait", r.stderr)

    def test_installed_mutate_finds_limits_in_site_packages(self):
        spec = os.path.join(self.tmp, "limits.json")
        with open(os.path.join(self.tmp, "code.txt"), "w") as fh:
            fh.write("alpha\n")
        with open(spec, "w") as fh:
            fh.write('[{"file": "code.txt", "old": "alpha", "new": "beta", "cmd": "pytest"}]')
        r = self.run_tool("mutate", "--check", spec, "--limits")
        self.assertIn("runs the full suite", r.stdout, r.stderr)

    def test_a_batch_runs_from_the_installed_tools(self):
        work = os.path.join(self.tmp, "w")
        os.makedirs(work)
        with open(os.path.join(work, "price.py"), "w") as fh:
            fh.write("def total(price, qty):\n    return price * qty\n")
        with open(os.path.join(work, "test_price.py"), "w") as fh:
            fh.write("import unittest\nfrom price import total\n\n"
                     "class T(unittest.TestCase):\n    def test_it(self):\n        self.assertEqual(total(2, 3), 6)\n")
        r = self.run_tool("mutate", "price.py", "price * qty", "price + qty", "--",
                          sys.executable, "-m", "unittest", "-q", "test_price", cwd=work)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("CAUGHT", r.stdout + r.stderr)


if __name__ == "__main__":
    unittest.main()
