import importlib.util
import json
import os
import plistlib
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

root = Path(__file__).resolve().parents[1]
file = root / "install.py"
spec = importlib.util.spec_from_file_location("install_router", file)
install = importlib.util.module_from_spec(spec)
spec.loader.exec_module(install)


class InstallerTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name) / "test user"
        self.source = Path(tmp.name) / "source"
        (self.source / "scripts").mkdir(parents=True)
        (self.source / "SKILL.md").write_text("sample")
        (self.source / "scripts/attention.py").write_text("import sys;print(sys.argv[1])")
        self.target = self.home / ".codex/skills/attention-router"
        self.plist = self.home / "Library/LaunchAgents/local.attention-router.plist"
        self.cmd = self.home / ".local/bin/attention"
        if os.name == "nt":
            self.cmd = self.cmd.with_suffix(".cmd")
        for mock in (
            patch.object(Path, "home", return_value=self.home),
            patch.dict(os.environ, {"CODEX_HOME": ""}),
            patch.object(install, "SOURCE", self.source),
            patch("builtins.print"),
        ):
            mock.start()
            self.addCleanup(mock.stop)

    def test_default_idempotent_and_cli(self):
        (self.source / "scripts/config.json").write_text("private")
        (self.source / "scripts/__pycache__").mkdir()
        install.main([])
        install.main([])
        self.assertFalse((self.target / "scripts/config.json").exists())
        self.assertFalse((self.target / "scripts/__pycache__").exists())
        self.assertFalse(self.plist.exists())
        self.assertTrue(self.cmd.is_file())
        if os.name != "nt":
            self.assertEqual(
                subprocess.check_output([str(self.cmd), "two words"], text=True), "two words\n"
            )

    def test_custom_directory_and_codex_home(self):
        install.main(["--skills-dir", str(self.home / "custom")])
        self.assertTrue((self.home / "custom/attention-router/SKILL.md").is_file())
        self.assertFalse(self.cmd.exists())
        os.environ["CODEX_HOME"] = str(self.home / "codex")
        install.main([])
        self.assertTrue((self.home / "codex/skills/attention-router/SKILL.md").is_file())

    @unittest.skipIf(os.name == "nt", "POSIX symlinks")
    def test_links_never_copied_or_overwritten(self):
        (self.source / "scripts/linked.py").symlink_to(self.source / "SKILL.md")
        install.main([])
        self.assertFalse((self.target / "scripts/linked.py").exists())
        (self.target / "SKILL.md").unlink()
        (self.target / "SKILL.md").symlink_to(self.source / "SKILL.md")
        with self.assertRaises(ValueError):
            install.main([])

    def test_local_edits_and_name_collision(self):
        self.cmd.parent.mkdir(parents=True)
        self.cmd.write_text("other")
        with self.assertRaises(ValueError):
            install.main([])
        self.assertFalse(self.target.exists())
        self.assertEqual(self.cmd.read_text(), "other")
        self.cmd.unlink()
        install.main([])
        (self.target / "SKILL.md").write_text("mine")
        with self.assertRaises(ValueError):
            install.main([])
        self.assertEqual((self.target / "SKILL.md").read_text(), "mine")

    def test_upgrade_checks_managed_files_and_preserves_local_state(self):
        install.main([])
        personal = self.target / "scripts/extra.py"
        personal.write_text("user-owned")
        config = self.target / "config.json"
        config.write_text("personal")
        (self.source / "SKILL.md").write_text("new")
        (self.source / "scripts/new.py").write_text("new")
        with self.assertRaises(ValueError):
            install.main([])
        install.main(["--upgrade"])
        install.main(["--upgrade"])
        self.assertEqual((self.target / "SKILL.md").read_text(), "new")
        self.assertEqual((self.target / "scripts/new.py").read_text(), "new")
        self.assertEqual(personal.read_text(), "user-owned")
        self.assertEqual(config.read_text(), "personal")
        self.assertEqual(
            json.loads((self.target / install.MANIFEST).read_bytes()),
            install.hashes(install.package(self.source)),
        )

    def test_upgrade_refuses_conflicts_before_writing(self):
        install.main([])
        (self.source / "SKILL.md").write_text("new")
        (self.source / "scripts/guard.py").write_text("new")
        collision = self.target / "scripts/guard.py"
        collision.write_text("personal")
        with self.assertRaises(ValueError):
            install.main(["--upgrade"])
        self.assertEqual(collision.read_text(), "personal")
        self.assertEqual((self.target / "SKILL.md").read_text(), "sample")
        collision.unlink()
        (self.target / "scripts/attention.py").write_text("local changes")
        with self.assertRaises(ValueError):
            install.main(["--upgrade"])
        self.assertEqual((self.target / "SKILL.md").read_text(), "sample")
        self.assertFalse(collision.exists())

    def test_legacy_upgrade_requires_known_inventory(self):
        install.main([])
        inventory = self.target / install.MANIFEST
        trusted = json.loads(inventory.read_bytes())
        inventory.unlink()
        (self.source / "SKILL.md").write_text("new")
        with self.assertRaises(ValueError):
            install.main(["--upgrade"])
        with patch.object(install, "LEGACY", trusted):
            install.main(["--upgrade"])
        self.assertTrue(inventory.is_file())
        self.assertEqual((self.target / "SKILL.md").read_text(), "new")

    @unittest.skipIf(os.name == "nt", "POSIX symlinks")
    def test_upgrade_rejects_linked_parent_and_manifest(self):
        install.main([])
        external = self.home / "other"
        external.mkdir()
        (self.source / "references").mkdir()
        (self.source / "references/demo.md").write_text("test")
        link = self.target / "references"
        link.symlink_to(external, target_is_directory=True)
        with self.assertRaises(ValueError):
            install.main(["--upgrade"])
        self.assertFalse((external / "demo.md").exists())
        link.unlink()
        manifest = self.target / install.MANIFEST
        manifest.unlink()
        manifest.symlink_to(external / "inventory")
        with self.assertRaises(ValueError):
            install.main(["--upgrade"])
        self.assertFalse((external / "inventory").exists())

    @patch.object(install.sys, "platform", "darwin")
    @patch.object(install.os, "getuid", return_value=4321, create=True)
    @patch.object(install, "launchctl")
    def test_card_worker_requires_subscription(self, ctl, uid):
        ctl.return_value = None
        install.main(["--mac-service", "--cards"])
        path = self.plist.with_name("local.attention-router.cards.plist")
        job = plistlib.loads(path.read_bytes())
        self.assertTrue(job["KeepAlive"])
        self.assertEqual(job["ThrottleInterval"], 60)
        legacy = dict(job, StartInterval=900)
        del legacy["KeepAlive"], legacy["ThrottleInterval"]
        path.write_bytes(plistlib.dumps(legacy))
        install.main(["--mac-service", "--cards", "--upgrade"])
        self.assertEqual(plistlib.loads(path.read_bytes()), job)
        self.assertEqual(job["ProgramArguments"][-2:], ["listen-cards", "--if-subscribed"])
        self.assertNotIn("EnvironmentVariables", job)
        self.assertNotIn("--send", job["ProgramArguments"])

    @patch.object(install.sys, "platform", "darwin")
    @patch.object(install.os, "getuid", return_value=4321, create=True)
    @patch.object(install, "launchctl")
    def test_watchdog_separate_and_stop_preflights_both(self, ctl, uid):
        ctl.return_value = None
        args = ["--mac-service", "--watchdog", "--send"]
        with self.assertRaises(ValueError):
            install.main(args)
        self.assertFalse(self.plist.exists())
        (self.source / "scripts/guard.py").write_text("independent")
        install.main(args)
        guard = self.plist.with_name("local.attention-router.guard.plist")
        data = plistlib.loads(guard.read_bytes())
        self.assertEqual(data["Label"], "local.attention-router.guard")
        self.assertEqual(
            data["ProgramArguments"],
            [install.PYTHON, "-B", str(self.target / "scripts/guard.py"), "--send"],
        )
        self.assertEqual(data["StartInterval"], 120)
        self.assertEqual(plistlib.loads(self.plist.read_bytes())["StartInterval"], 60)

        def status(action, job, **kwargs):
            if action == "print":
                return f"path = {guard if job.endswith('.guard') else self.plist}\n"

        ctl.reset_mock()
        ctl.side_effect = status
        install.main(args)
        self.assertEqual(ctl.call_count, 2)
        ctl.side_effect = lambda *a, **kw: (
            status(*a, **kw) + ("pid = 1234\n" if not a[1].endswith(".guard") else "")
        )
        for flags in [["--stop"], args + ["--upgrade"]]:
            with self.assertRaises(ValueError):
                install.main(flags)
        self.assertTrue(all(c.args[0] == "print" for c in ctl.call_args_list))
        ctl.side_effect = status
        install.main(["--stop"])
        for label in ("local.attention-router", "local.attention-router.guard"):
            ctl.assert_any_call("bootout", "gui/4321/" + label)
            ctl.assert_any_call("disable", "gui/4321/" + label)
        self.assertTrue(self.plist.exists() and guard.exists())

    @patch.object(install.sys, "platform", "darwin")
    @patch.object(install.os, "getuid", return_value=4321, create=True)
    @patch.object(install, "launchctl")
    def test_service_defaults_and_stop(self, ctl, uid):
        ctl.return_value = None
        install.main(["--mac-service"])
        job = plistlib.loads(self.plist.read_bytes())
        self.assertEqual(job["StartInterval"], 60)
        self.assertEqual(
            job["ProgramArguments"],
            [os.path.abspath(sys.executable), "-B", str(self.target / "scripts/attention.py"), "cycle"],
        )
        self.assertNotIn("EnvironmentVariables", job)
        ctl.assert_any_call("bootstrap", "gui/4321", str(self.plist))
        ctl.reset_mock()
        ctl.return_value = f"path = {self.plist}\n"
        install.main(["--mac-service"])
        self.assertEqual(ctl.call_count, 1)
        with self.assertRaises(ValueError):
            install.main(["--mac-service", "--send"])
        install.main(["--stop"])
        ctl.assert_any_call("disable", "gui/4321/local.attention-router")
        ctl.assert_any_call("bootout", "gui/4321/local.attention-router")
        self.assertTrue(self.plist.is_file())
        ctl.return_value = None
        install.main(["--mac-service", "--send"])
        self.assertEqual(plistlib.loads(self.plist.read_bytes())["ProgramArguments"][-1], "--send")

    @patch.object(install.sys, "platform", "darwin")
    @patch.object(install.os, "getuid", return_value=4321, create=True)
    @patch.object(install, "launchctl")
    def test_no_interruption_or_foreign_replacement(self, ctl, uid):
        ctl.return_value = None
        install.main(["--mac-service"])
        ctl.reset_mock()
        for state in ("path = elsewhere", f"path = {self.plist}\npid = 1234"):
            ctl.return_value = state
            with self.assertRaises(ValueError):
                install.main(["--stop"])
        self.assertTrue(all(call.args[0] == "print" for call in ctl.call_args_list))
        self.plist.write_text("foreign")
        with self.assertRaises(ValueError):
            install.main(["--mac-service"])
        self.assertEqual(self.plist.read_text(), "foreign")

    @patch.object(install.sys, "platform", "darwin")
    @patch.object(install.os, "getuid", return_value=4321, create=True)
    @patch.object(install, "launchctl")
    def test_replies_explicit_opt_in_and_upgrade(self, ctl, uid):
        replies = self.plist.with_name("local.attention-router.replies.plist")
        cmd = [install.PYTHON, "-B", str(self.target / "scripts/attention.py"), "listen-replies"]
        args = ["--mac-service", "--send", "--watchdog"]
        (self.source / "scripts/guard.py").write_text("guard")
        ctl.return_value = None
        install.main(args)
        self.assertFalse(replies.exists())
        self.assertFalse(any(".replies" in str(c) for c in ctl.call_args_list))

        def status(action, job, *args, **kwargs):
            if action != "print":
                return
            path = self.plist.with_name(job.split("/")[-1] + ".plist")
            if not path.exists():
                return
            text = f"path = {path}\n"
            if path == replies:
                text += (
                    f"pid = 633\nprogram = {install.PYTHON}\narguments = {{\n"
                    + "\n".join(cmd)
                    + "\n}\n"
                )
            return text

        ctl.reset_mock()
        ctl.side_effect = status
        args.append("--replies")
        install.main(args)
        data = plistlib.loads(replies.read_bytes())
        self.assertEqual(data["Label"], "local.attention-router.replies")
        self.assertEqual(data["ProgramArguments"], cmd)
        self.assertNotIn("EnvironmentVariables", data)
        self.assertNotIn("StartInterval", data)
        self.assertTrue(data["RunAtLoad"])
        self.assertTrue(data["KeepAlive"])
        self.assertEqual(data["ThrottleInterval"], 60)
        ctl.assert_any_call("bootstrap", "gui/4321", str(replies))

        ctl.reset_mock()
        (self.source / "SKILL.md").write_text("another version")
        install.main(args + ["--upgrade"])
        self.assertEqual((self.target / "SKILL.md").read_text(), "another version")
        self.assertTrue(all(c.args[0] == "print" for c in ctl.call_args_list))
        install.main(["--stop"])
        for label in (
            "local.attention-router",
            "local.attention-router.guard",
            "local.attention-router.replies",
        ):
            ctl.assert_any_call("disable", "gui/4321/" + label)
            ctl.assert_any_call("bootout", "gui/4321/" + label)

    @patch.object(install.sys, "platform", "darwin")
    @patch.object(install.os, "getuid", return_value=4321, create=True)
    @patch.object(install, "launchctl")
    def test_replies_foreign_listener_not_stopped(self, ctl, uid):
        ctl.return_value = None
        with self.assertRaises(SystemExit), patch("sys.stderr"):
            install.main(["--replies"])
        ctl.assert_not_called()
        install.main(["--mac-service", "--replies"])
        ctl.reset_mock()
        path = self.plist.with_name("local.attention-router.replies.plist")
        for wrong in ("program = /other", "arguments = {\npython\n-B\nother.py\n}"):
            ctl.return_value = f"path = {path}\npid = 419\n{wrong}\n"
            with self.assertRaises(ValueError):
                install.main(["--stop"])
        self.assertTrue(all(c.args[0] == "print" for c in ctl.call_args_list))


if __name__ == "__main__":
    unittest.main()
