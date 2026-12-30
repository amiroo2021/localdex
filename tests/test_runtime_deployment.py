"""Offline regression tests for the incremental runtime deployment protocol."""
import importlib.util
import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest

SPEC = importlib.util.spec_from_file_location(
    "runtime_deploy", Path(__file__).resolve().parents[1] / "scripts/runtime_deploy.py"
)
D = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(D)


def make_meta(data, mode="100644"):
    return D.entry(D.blob(data), mode, len(data))


def manifest(revision, files):
    return {"schema": 1, "revision": revision * 40,
            "files": {name: make_meta(data) for name, data in files.items()}}


class RuntimeDeploymentTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.base = Path(self.temp.name)
        self.root = self.base / "mydex"
        self.root.mkdir()
        self.calls = []
        self.new_work()

    def tearDown(self):
        self.temp.cleanup()

    def new_work(self):
        self.work = Path(tempfile.mkdtemp(dir=self.base))

    def prepare(self, revision, files):
        target = manifest(revision, files)

        def fetch(rev, name, path, meta):
            self.calls.append(name)
            path.write_bytes(files[name])

        return D.prepare(self.root, target, self.work, fetch)

    def complete(self, plan):
        D.begin(self.root, plan)
        D.apply(self.root, self.work, plan)
        D.finalize(self.root, plan)

    def test_runtime_allowlist_and_tree_validation(self):
        files = {
            "localdex_bot.py": b"bot",
            "plugins/trade/agents/x_new_agent.py": b"agent",
            "plugins/trade/plugin.yaml": b"plugin",
            "plugins/backtest/GoldenFib/goldenfibo/static/app.js": b"js",
            "plugins/backtest/GoldenFib/SOURCE_MANIFEST.json": b"source",
            "plugins/trade/vendor/mt5_bridge/mql5/Experts/MT5SocketClient.mq5": b"ea",
            "tests/test_installer.py": b"test",
            "plugins/backtest/GoldenFib/tests/test_engine.py": b"test",
            "plugins/backtest/GoldenFib/reference/legacy/file.py": b"legacy",
            "plugins/trade/tests/fixture.py": b"test",
            "plugins/trade/test_helper.py": b"test",
            "plugins/trade/agents/readme.md": b"doc",
            "plugins/backtest/GoldenFib/data/local.py": b"data",
            "docs/example.md": b"doc",
        }
        def tree():
            return {"truncated": False, "tree": [
                {"path": name, "type": "blob", **make_meta(data)}
                for name, data in files.items()
            ]}
        selected = D.target_manifest(tree(), "a"*40, required={"localdex_bot.py"})["files"]
        self.assertEqual(set(selected), set(list(files)[:6]))
        broken = tree()
        broken["truncated"] = True
        with self.assertRaises(RuntimeError):
            D.target_manifest(broken, "a"*40, required=set())
        files[".env"] = b"secret"
        with self.assertRaises(RuntimeError):
            D.target_manifest(tree(), "a"*40, required=set())

    def test_fresh_incremental_and_obsolete_removal(self):
        env = self.root / ".env"
        env.write_bytes(b"synthetic=secret\n")
        data = self.root / "plugins/backtest/GoldenFib/data"
        data.mkdir(parents=True)
        db = data / "backtest_klines.sqlite"
        db.write_bytes(b"synthetic database")
        (self.root / ".venv").mkdir()
        (self.root / ".venv/dependencies").write_text("installed")
        (self.root / "journals").mkdir()
        (self.root / "journals/record.json").write_text("persistent")
        files = {"localdex_bot.py": b"v1", "requirements.txt": b"same",
                 "install_dependencies.sh": b"same", "plugins/trade/agents/x_old_agent.py": b"old"}
        first = self.prepare("a", files)
        self.assertTrue(first["dependencies_changed"])
        self.assertFalse((self.root / D.PENDING).exists())
        self.complete(first)
        self.assertEqual(set(self.calls), set(files))
        self.assertFalse((self.root / ".git").exists())
        self.assertFalse((self.root / ".venv.previous").exists())
        self.assertFalse((self.root / D.PENDING).exists())

        self.new_work()
        self.calls.clear()
        second_files = {**files, "localdex_bot.py": b"v2",
                        "plugins/trade/agents/x_new_agent.py": b"new"}
        del second_files["plugins/trade/agents/x_old_agent.py"]
        second = self.prepare("b", second_files)
        self.assertEqual(set(self.calls), {"localdex_bot.py", "plugins/trade/agents/x_new_agent.py"})
        self.assertEqual(second["obsolete"], ["plugins/trade/agents/x_old_agent.py"])
        self.assertFalse(second["dependencies_changed"])
        self.complete(second)
        self.assertEqual(env.read_bytes(), b"synthetic=secret\n")
        self.assertEqual(db.read_bytes(), b"synthetic database")
        self.assertEqual((self.root / "journals/record.json").read_text(), "persistent")
        self.assertEqual((self.root / ".venv/dependencies").read_text(), "installed")
        self.assertFalse((self.root / "plugins/trade/agents/x_old_agent.py").exists())

        self.new_work()
        self.calls.clear()
        same = self.prepare("b", second_files)
        self.assertEqual(self.calls, [])
        self.assertEqual(same["changed"], [])
        self.assertFalse(same["dependencies_changed"])

    def test_bad_fetch_does_not_mutate_installation(self):
        target = manifest("a", {"localdex_bot.py": b"good"})
        with self.assertRaises(RuntimeError):
            D.prepare(self.root, target, self.work,
                      lambda rev, name, path, meta: path.write_bytes(b"bad"))
        self.assertFalse((self.root / "localdex_bot.py").exists())
        self.assertFalse((self.root / D.PENDING).exists())

    def test_local_collision_preserved(self):
        (self.root / "localdex_bot.py").write_text("local")
        with self.assertRaisesRegex(RuntimeError, "collision"):
            self.prepare("a", {"localdex_bot.py": b"remote"})
        self.assertEqual((self.root / "localdex_bot.py").read_text(), "local")

    def test_symlink_and_hardlink_rejected(self):
        external = self.base / "external"
        external.write_text("external")
        path = self.root / "localdex_bot.py"
        path.symlink_to(external)
        with self.assertRaisesRegex(RuntimeError, "Unsafe"):
            self.prepare("a", {"localdex_bot.py": b"remote"})
        path.unlink()
        os.link(external, path)
        with self.assertRaisesRegex(RuntimeError, "Unsafe"):
            self.prepare("a", {"localdex_bot.py": b"remote"})
        self.assertEqual(external.read_text(), "external")

    def test_interrupted_apply_recovery_and_dependencies(self):
        first = self.prepare("a", {"localdex_bot.py": b"v1", "requirements.txt": b"old"})
        self.complete(first)
        self.new_work()
        plan = self.prepare("b", {"localdex_bot.py": b"v2", "requirements.txt": b"new"})
        D.begin(self.root, plan)
        D.apply(self.root, self.work, plan)
        # Simulate termination before pip/services complete and metadata finalizes.
        self.assertTrue((self.root / D.PENDING).exists())
        self.new_work()
        self.calls.clear()
        retry = self.prepare("b", {"localdex_bot.py": b"v2", "requirements.txt": b"new"})
        self.assertEqual(self.calls, [])
        self.assertTrue(retry["pending"])
        self.assertTrue(retry["dependencies_changed"])
        self.complete(retry)
        self.assertFalse((self.root / D.PENDING).exists())
        self.assertEqual(D.read_json(self.root / D.MANIFEST)["revision"], "b"*40)

    def test_historical_redeployment_after_failure(self):
        first = self.prepare("a", {"localdex_bot.py": b"a"})
        self.complete(first)
        self.new_work()
        second = self.prepare("b", {"localdex_bot.py": b"b", "plugins/trade/agents/x_new.py": b"new"})
        D.begin(self.root, second)
        D.apply(self.root, self.work, second)
        self.new_work()
        recovery = self.prepare("a", {"localdex_bot.py": b"a"})
        self.assertEqual(recovery["obsolete"], ["plugins/trade/agents/x_new.py"])
        self.complete(recovery)
        self.assertEqual((self.root / "localdex_bot.py").read_bytes(), b"a")

    def test_git_migration_without_network_and_no_local_git_after_success(self):
        def git(*args):
            return subprocess.check_output(["git", "-C", str(self.root), *args],
                                           stderr=subprocess.DEVNULL)
        git("init", "-b", "main")
        git("config", "user.name", "Test")
        git("config", "user.email", "test@example.invalid")
        git("remote", "add", "origin", "https://github.com/amiroo2021/localdex.git")
        (self.root / "localdex_bot.py").write_bytes(b"same")
        (self.root / "tests").mkdir()
        (self.root / "tests/test_legacy.py").write_bytes(b"test")
        (self.root / ".gitignore").write_text(".env\n")
        git("add", ".")
        git("commit", "-m", "synthetic")
        git("update-ref", "refs/remotes/origin/main", "HEAD")
        (self.root / ".env").write_bytes(b"SECRET=synthetic")
        plan = self.prepare("a", {"localdex_bot.py": b"same",
                                  "plugins/trade/agents/x_new_agent.py": b"new"})
        self.assertTrue(plan["legacy"])
        self.assertEqual(self.calls, ["plugins/trade/agents/x_new_agent.py"])
        self.assertIn("tests/test_legacy.py", plan["obsolete"])
        D.begin(self.root, plan)
        D.apply(self.root, self.work, plan)
        self.assertTrue((self.root / ".git").is_dir())
        D.finalize(self.root, plan)
        self.assertFalse((self.root / ".git").exists())
        self.assertFalse((self.root / "tests").exists())
        self.assertEqual((self.root / ".env").read_bytes(), b"SECRET=synthetic")

    def test_untracked_data_not_removed_and_tampered_staging_refused(self):
        first = self.prepare("a", {"localdex_bot.py": b"first"})
        self.complete(first)
        (self.root / "custom.json").write_text("local user data")
        self.new_work()
        second = self.prepare("b", {"localdex_bot.py": b"second"})
        D.begin(self.root, second)
        (self.work / "runtime-downloads/localdex_bot.py").write_bytes(b"tamper")
        with self.assertRaisesRegex(RuntimeError, "Staged integrity"):
            D.apply(self.root, self.work, second)
        self.assertEqual((self.root / "localdex_bot.py").read_bytes(), b"first")
        self.assertEqual((self.root / "custom.json").read_text(), "local user data")


    def test_bootstrap_pins_engine_and_historical_tree(self):
        import sys
        bin_dir = self.base / "commands"
        bin_dir.mkdir()
        (bin_dir / "id").write_text("#!/bin/sh\necho 0\n")
        (bin_dir / "id").chmod(0o755)
        current, current_tree = "a"*40, "c"*40
        old, old_tree = "b"*40, "d"*40
        engine = (
            b'#!/bin/bash\nset -euo pipefail\n'
            b'echo "ENGINE=$LOCALDEX_BOOTSTRAP_ENGINE_REVISION"\n'
            b'echo "TARGET=$LOCALDEX_BOOTSTRAP_REVISION"\n'
            b'test -f "$LOCALDEX_BOOTSTRAP_WORK/tree.json"\n'
        )
        helper = b"# synthetic deployment helper\n"
        tree = {"sha": current_tree, "truncated": False, "tree": [
            {"path": "scripts/install_portable.sh", "type": "blob", **make_meta(engine)},
            {"path": "scripts/runtime_deploy.py", "type": "blob", **make_meta(helper)},
        ]}
        responses = {
            "/commits/main": json.dumps({"sha": current, "commit": {"tree": {"sha": current_tree}}}).encode(),
            "/commits/" + old: json.dumps({"sha": old, "commit": {"tree": {"sha": old_tree}}}).encode(),
            "/git/trees/" + current_tree: json.dumps(tree).encode(),
            "/git/trees/" + old_tree: json.dumps({"sha": old_tree, "truncated": False, "tree": []}).encode(),
            "/" + current + "/scripts/install_portable.sh": engine,
            "/" + current + "/scripts/runtime_deploy.py": helper,
        }
        mock = bin_dir / "curl"
        mock.write_text(
            "#!" + sys.executable + "\nimport sys\nfrom pathlib import Path\n"
            + "from urllib.parse import urlparse\n"
            + "responses = " + repr(responses) + "\n"
            + "args = sys.argv[1:]\n"
            + "url = next(a for a in args if a.startswith('https://'))\n"
            + "path = urlparse(url).path\n"
            + "matches = [v for k,v in responses.items() if path.endswith(k)]\n"
            + "assert len(matches) == 1, path\n"
            + "Path(args[args.index('-o')+1]).write_bytes(matches[0])\n"
        )
        mock.chmod(0o755)
        bootstrap = Path(__file__).resolve().parents[1] / "install.sh"
        env = {**os.environ, "PATH": str(bin_dir) + os.pathsep + os.environ["PATH"],
               "LOCALDEX_INSTALL_REVISION": old}
        result = subprocess.run(["bash", str(bootstrap)], env=env, text=True,
                                capture_output=True, check=True)
        self.assertIn("ENGINE=" + current, result.stdout)
        self.assertIn("TARGET=" + old, result.stdout)


if __name__ == "__main__":
    unittest.main()
