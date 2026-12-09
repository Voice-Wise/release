"""验证 macOS 构建、快速 DMG、公证空窗并发（Sentry/Draft）、双 Staple 与失败清理草稿逻辑。"""

import importlib.util
import json
import os
import plistlib
import stat
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

SPEC = importlib.util.spec_from_file_location(
    "macos_bundle_notarize", Path(__file__).with_name("macos-bundle-notarize.py")
)
MODULE = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(MODULE)


class MacosBundleNotarizeTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.old_cwd = Path.cwd()
        os.chdir(self.root)
        self.addCleanup(os.chdir, self.old_cwd)
        (self.root / "src-tauri").mkdir()
        (self.root / "src-tauri/tauri.conf.json").write_text(
            json.dumps({"productName": "LiveType", "version": "2.3.1-nightly.1"}),
            encoding="utf-8",
        )

    def test_build_signed_app_strips_notary_and_updater_env(self):
        target_dir = self.root / "target"
        app_path = target_dir / "aarch64-apple-darwin/release/bundle/macos/LiveType.app"
        captured_envs = []
        captured_cmds = []

        def fake_run_cmd(command, *, env=None, capture=False, redact_flags=None):
            captured_cmds.append(command)
            captured_envs.append(env)
            if command[:4] == ["bun", "run", "tauri", "build"]:
                app_path.mkdir(parents=True)
            return subprocess.CompletedProcess(command, 0, "", "")

        with patch.dict(
            os.environ,
            {
                "CARGO_TARGET_DIR": str(target_dir),
                "APPLE_SIGNING_IDENTITY": "Developer ID Application: Test",
                "APPLE_ID": "apple@example.com",
                "APPLE_PASSWORD": "secret",
                "APPLE_TEAM_ID": "TEAM123",
                "TAURI_SIGNING_PRIVATE_KEY": "priv-key",
            },
        ), patch.object(MODULE, "run_cmd", side_effect=fake_run_cmd):
            built = MODULE.build_signed_app("aarch64-apple-darwin", "LiveType")

        self.assertEqual(built, app_path)
        self.assertEqual(captured_cmds[0][:6], ["bun", "run", "tauri", "build", "--target", "aarch64-apple-darwin"])
        self.assertIn("--bundles", captured_cmds[0])
        self.assertIn("app", captured_cmds[0])
        build_env = captured_envs[0]
        self.assertEqual(build_env["APPLE_SIGNING_IDENTITY"], "Developer ID Application: Test")
        for removed in ("APPLE_ID", "APPLE_PASSWORD", "APPLE_TEAM_ID", "TAURI_SIGNING_PRIVATE_KEY"):
            self.assertNotIn(removed, build_env)
        self.assertEqual(captured_cmds[1][:4], ["codesign", "--verify", "--deep", "--strict"])

    def test_create_fast_dmg_falls_back_to_hdiutil_when_diskutil_unsupported(self):
        app_path = self.root / "LiveType.app"
        app_path.mkdir()
        dmg_path = self.root / "out/LiveType_2.3.1-nightly.1_aarch64.dmg"
        invoked = []

        def fake_run_cmd(command, **kwargs):
            invoked.append(command)
            if command[0] == "ditto":
                Path(command[2]).mkdir(parents=True, exist_ok=True)
            elif command[0] == "hdiutil":
                Path(command[-1]).write_bytes(b"dmg-fallback")
            return subprocess.CompletedProcess(command, 0, "", "")

        failed_probe = subprocess.CompletedProcess(["diskutil"], 1, "", "Unknown verb image")
        with patch.object(MODULE.subprocess, "run", return_value=failed_probe) as probe_run, \
             patch.object(MODULE, "run_cmd", side_effect=fake_run_cmd):
            MODULE.create_fast_dmg(app_path, dmg_path, "LiveType", "Developer ID")

        self.assertTrue(dmg_path.is_file())
        self.assertIn("ULMO", probe_run.call_args.args[0])
        self.assertTrue(any(cmd[0] == "hdiutil" and "ULMO" in cmd for cmd in invoked))
        self.assertTrue(any(cmd[:3] == ["codesign", "--force", "--sign"] for cmd in invoked))

    def test_submit_notarization_accepts_and_rejects_invalid_status(self):
        dmg_path = self.root / "LiveType.dmg"
        dmg_path.write_bytes(b"dmg")

        ok = subprocess.CompletedProcess([], 0, json.dumps({"id": "sub-1", "status": "Accepted"}), "")
        with patch.object(MODULE, "run_cmd", return_value=ok):
            res = MODULE.submit_notarization(
                dmg_path, apple_id="a", apple_password="p", apple_team_id="t"
            )
        self.assertEqual(res["id"], "sub-1")

        bad = subprocess.CompletedProcess([], 0, json.dumps({"id": "sub-2", "status": "Invalid"}), "")
        log_res = subprocess.CompletedProcess([], 0, '{"issues":[]}', "")
        with patch.object(MODULE, "run_cmd", side_effect=[bad, log_res]):
            with self.assertRaisesRegex(RuntimeError, "Apple 公证未通过"):
                MODULE.submit_notarization(
                    dmg_path, apple_id="a", apple_password="p", apple_team_id="t"
                )

    def test_build_updater_archive_and_sig_maps_env_vars(self):
        macos_dir = self.root / "bundle/macos"
        app_path = macos_dir / "LiveType.app"
        app_path.mkdir(parents=True)
        captured = {}

        def fake_run_cmd(command, *, env=None, **kwargs):
            if command[0] == "tar":
                Path(command[2]).write_bytes(b"tgz-bytes")
            elif command[:4] == ["bun", "run", "tauri", "signer"]:
                captured["env"] = env
                Path(f"{command[5]}.sig").write_text("BASE64SIG\n", encoding="utf-8")
            return subprocess.CompletedProcess(command, 0, "", "")

        with patch.dict(
            os.environ,
            {
                "TAURI_SIGNING_PRIVATE_KEY": "my-priv-key",
                "TAURI_SIGNING_PRIVATE_KEY_PASSWORD": "my-pw",
            },
        ), patch.object(MODULE, "run_cmd", side_effect=fake_run_cmd):
            tar_gz, sig = MODULE.build_updater_archive_and_sig(app_path)

        self.assertEqual(tar_gz.name, "LiveType.app.tar.gz")
        self.assertEqual(sig.name, "LiveType.app.tar.gz.sig")
        self.assertEqual(captured["env"]["TAURI_PRIVATE_KEY"], "my-priv-key")
        self.assertEqual(captured["env"]["TAURI_PRIVATE_KEY_PASSWORD"], "my-pw")
        self.assertNotIn("TAURI_SIGNING_PRIVATE_KEY", captured["env"])

    def test_execute_cleans_up_draft_when_notarization_fails(self):
        target_dir = self.root / "target"
        app_path = target_dir / "aarch64-apple-darwin/release/bundle/macos/LiveType.app"
        app_path.mkdir(parents=True)
        draft_state = self.root / "draft.json"
        draft_state.write_text('{"draft_id": 12}', encoding="utf-8")
        cleanup_called = []

        class FakeProc:
            def wait(self):
                return 0

        def fake_spawn(command, log_path, **kwargs):
            log_path.write_text("ok\n", encoding="utf-8")
            return FakeProc(), open(os.devnull, "w"), log_path

        args = type(
            "Args",
            (),
            {
                "channel": "nightly",
                "target": "aarch64-apple-darwin",
                "release_tools_dir": ".release-tools",
                "draft_state": str(draft_state),
                "verify_only": False,
            },
        )()

        with patch.dict(
            os.environ,
            {
                "CARGO_TARGET_DIR": str(target_dir),
                "RELEASE_VERSION": "2.3.1-nightly.1",
                "APPLE_SIGNING_IDENTITY": "DevID",
                "APPLE_ID": "a@b.c",
                "APPLE_PASSWORD": "pw",
                "APPLE_TEAM_ID": "T1",
                "SENTRY_AUTH_TOKEN": "s-tok",
                "GH_TOKEN": "g-tok",
            },
        ), patch.object(MODULE, "build_signed_app", return_value=app_path), \
             patch.object(MODULE, "create_fast_dmg"), \
             patch.object(MODULE, "spawn_background_task", side_effect=fake_spawn), \
             patch.object(MODULE, "submit_notarization", side_effect=RuntimeError("notary failed")), \
             patch.object(MODULE, "cleanup_draft_if_needed", side_effect=lambda *a: cleanup_called.append(a)):
            with self.assertRaisesRegex(RuntimeError, "notary failed"):
                MODULE.execute(args)

        self.assertEqual(len(cleanup_called), 1)

    def _create_fake_app(self, shell_body, exe_name="livetype"):
        app_path = self.root / "LiveType.app"
        macos_dir = app_path / "Contents" / "MacOS"
        macos_dir.mkdir(parents=True, exist_ok=True)
        info_plist = app_path / "Contents" / "Info.plist"
        info_plist.write_bytes(plistlib.dumps({"CFBundleExecutable": exe_name}))
        exe_path = macos_dir / exe_name
        exe_path.write_text(f"#!/bin/sh\n{shell_body}\n", encoding="utf-8")
        exe_path.chmod(exe_path.stat().st_mode | stat.S_IXUSR)
        return app_path

    def test_smoke_test_app_launch_passes_with_isolated_env(self):
        env_dump = self.root / "captured-env.txt"
        app_path = self._create_fake_app(
            f"""
mkdir -p "$HOME/.livetype/logs"
printf '{{"text":"action=app.setup.background_warmup_done"}}\\n' > "$HOME/.livetype/logs/latest.jsonl"
printf '%s\\n%s\\n%s\\n' "$HOME" "$LIVETYPE_TEST_HOME_DIR" "$TMPDIR" > "{env_dump}"
exec sleep 10
"""
        )
        reports_dir = self.root / "DiagnosticReports"
        reports_dir.mkdir()

        MODULE.smoke_test_app_launch(
            app_path, duration_seconds=1.0, report_dirs=[reports_dir]
        )

        lines = env_dump.read_text(encoding="utf-8").splitlines()
        self.assertEqual(len(lines), 3)
        captured_home, captured_test_home, captured_tmp = lines
        self.assertNotEqual(captured_home, str(Path.home()))
        self.assertEqual(captured_home, captured_test_home)
        self.assertTrue(captured_tmp.endswith("/tmp"))

    def test_smoke_test_app_launch_fails_on_crash_signal(self):
        app_path = self._create_fake_app("kill -SEGV $$")
        reports_dir = self.root / "DiagnosticReports"
        reports_dir.mkdir()

        with self.assertRaisesRegex(RuntimeError, "SIGSEGV"):
            MODULE.smoke_test_app_launch(
                app_path, duration_seconds=1.0, report_dirs=[reports_dir]
            )

    def test_smoke_test_app_launch_fails_on_early_zero_exit(self):
        app_path = self._create_fake_app("exit 0")
        reports_dir = self.root / "DiagnosticReports"
        reports_dir.mkdir()

        with self.assertRaisesRegex(RuntimeError, "exit\\(0\\)"):
            MODULE.smoke_test_app_launch(
                app_path, duration_seconds=1.0, report_dirs=[reports_dir]
            )

    def test_smoke_test_app_launch_fails_when_new_diagnostic_report_appears(self):
        reports_dir = self.root / "DiagnosticReports"
        reports_dir.mkdir()
        app_path = self._create_fake_app(
            f"""
printf 'crash\\n' > "{reports_dir}/livetype-2026-12-09-999999.ips"
exec sleep 10
"""
        )

        with self.assertRaisesRegex(RuntimeError, "新增崩溃报告"):
            MODULE.smoke_test_app_launch(
                app_path, duration_seconds=1.0, report_dirs=[reports_dir]
            )


if __name__ == "__main__":
    unittest.main()
