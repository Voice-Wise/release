"""验证 Sentry sourcemap 上传脚本优先读取 dist-sourcemaps、合并 JS 并兼容回退 dist。"""

import json
import os
import stat
import subprocess
import tempfile
import unittest
from pathlib import Path

SCRIPT_PATH = Path(__file__).with_name("upload-sentry-release-assets.sh")


def create_fake_sentry_cli(bin_dir: Path, record_file: Path) -> None:
    """创建假 sentry-cli，记录每次调用参数及上传目录下的文件快照。"""
    cli_path = bin_dir / "sentry-cli"
    cli_path.write_text(
        "#!/usr/bin/env python3\n"
        "import json, os, sys\n"
        "from pathlib import Path\n"
        f"record = Path({str(record_file)!r})\n"
        "args = sys.argv[1:]\n"
        "entry = {'args': args}\n"
        "if len(args) >= 2 and args[0] == 'sourcemaps' and args[1] == 'upload':\n"
        "    upload_dir = Path(args[-1])\n"
        "    entry['upload_dir'] = str(upload_dir)\n"
        "    entry['files'] = sorted(\n"
        "        str(p.relative_to(upload_dir)) for p in upload_dir.rglob('*') if p.is_file()\n"
        "    )\n"
        "with record.open('a', encoding='utf-8') as f:\n"
        "    f.write(json.dumps(entry, ensure_ascii=False) + '\\n')\n"
        "if len(args) >= 4 and args[0] == 'releases' and args[3] == 'info':\n"
        "    sys.exit(1)\n",
        encoding="utf-8",
    )
    cli_path.chmod(cli_path.stat().st_mode | stat.S_IXUSR)


class UploadSentryReleaseAssetsTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.work = self.root / "work"
        self.work.mkdir()
        self.bin_dir = self.root / "bin"
        self.bin_dir.mkdir()
        self.runner_temp = self.root / "runner-temp"
        self.runner_temp.mkdir()
        self.record_file = self.root / "sentry-calls.jsonl"
        create_fake_sentry_cli(self.bin_dir, self.record_file)

    def run_script(self, extra_env=None):
        env = os.environ.copy()
        env.update(
            {
                "PATH": f"{self.bin_dir}:{env.get('PATH', '')}",
                "RUNNER_TEMP": str(self.runner_temp),
                "SENTRY_AUTH_TOKEN": "test-token",
                "SENTRY_RELEASE": "voicewise@2.3.1-nightly.1",
                "SENTRY_DIST": "macos-aarch64",
            }
        )
        env.pop("SENTRY_SOURCEMAP_DIR", None)
        env.pop("SENTRY_BUNDLE_DIR", None)
        if extra_env:
            env.update(extra_env)
        return subprocess.run(
            ["bash", str(SCRIPT_PATH)],
            cwd=self.work,
            env=env,
            text=True,
            capture_output=True,
        )

    def read_calls(self):
        if not self.record_file.exists():
            return []
        return [
            json.loads(line)
            for line in self.record_file.read_text(encoding="utf-8").splitlines()
            if line.strip()
        ]

    def test_prefers_dist_sourcemaps_and_merges_dist_js_in_staging(self):
        (self.work / "dist/assets").mkdir(parents=True)
        (self.work / "dist/assets/main.js").write_text("console.log(1);", encoding="utf-8")
        (self.work / "dist-sourcemaps/assets").mkdir(parents=True)
        (self.work / "dist-sourcemaps/assets/main.js.map").write_text("{}", encoding="utf-8")

        result = self.run_script()
        self.assertEqual(result.returncode, 0, result.stderr)

        calls = self.read_calls()
        upload_call = next(c for c in calls if c["args"][:2] == ["sourcemaps", "upload"])
        self.assertEqual(
            upload_call["files"],
            ["assets/main.js", "assets/main.js.map"],
        )
        # 临时合并目录应在脚本退出后清理干净，且 dist/ 仍保持 0 个 .map。
        self.assertFalse(Path(upload_call["upload_dir"]).exists())
        self.assertEqual(list((self.work / "dist").rglob("*.map")), [])

    def test_uploads_dist_sourcemaps_directly_when_dist_missing(self):
        (self.work / "dist-sourcemaps/assets").mkdir(parents=True)
        (self.work / "dist-sourcemaps/assets/app.js.map").write_text("{}", encoding="utf-8")

        result = self.run_script()
        self.assertEqual(result.returncode, 0, result.stderr)

        calls = self.read_calls()
        upload_call = next(c for c in calls if c["args"][:2] == ["sourcemaps", "upload"])
        self.assertEqual(upload_call["upload_dir"], "dist-sourcemaps")
        self.assertEqual(upload_call["files"], ["assets/app.js.map"])

    def test_falls_back_to_dist_when_dist_sourcemaps_absent(self):
        (self.work / "dist/assets").mkdir(parents=True)
        (self.work / "dist/assets/legacy.js").write_text("console.log(2);", encoding="utf-8")
        (self.work / "dist/assets/legacy.js.map").write_text("{}", encoding="utf-8")

        result = self.run_script()
        self.assertEqual(result.returncode, 0, result.stderr)

        calls = self.read_calls()
        upload_call = next(c for c in calls if c["args"][:2] == ["sourcemaps", "upload"])
        self.assertEqual(upload_call["upload_dir"], "dist")
        self.assertEqual(
            upload_call["files"],
            ["assets/legacy.js", "assets/legacy.js.map"],
        )

    def test_respects_explicit_sentry_sourcemap_dir(self):
        (self.work / "custom-maps/assets").mkdir(parents=True)
        (self.work / "custom-maps/assets/entry.js.map").write_text("{}", encoding="utf-8")
        (self.work / "dist-sourcemaps/assets").mkdir(parents=True)
        (self.work / "dist-sourcemaps/assets/ignored.js.map").write_text("{}", encoding="utf-8")

        result = self.run_script({"SENTRY_SOURCEMAP_DIR": "custom-maps"})
        self.assertEqual(result.returncode, 0, result.stderr)

        calls = self.read_calls()
        upload_call = next(c for c in calls if c["args"][:2] == ["sourcemaps", "upload"])
        self.assertEqual(upload_call["upload_dir"], "custom-maps")
        self.assertEqual(upload_call["files"], ["assets/entry.js.map"])

    def test_fails_when_no_sourcemap_files_exist(self):
        (self.work / "dist/assets").mkdir(parents=True)
        (self.work / "dist/assets/only.js").write_text("console.log(3);", encoding="utf-8")

        result = self.run_script()
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("构建缺少必须上传的前端 sourcemap", result.stderr)
        self.assertEqual(self.read_calls(), [])


if __name__ == "__main__":
    unittest.main()
