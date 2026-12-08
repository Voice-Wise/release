"""验证纯 macOS 发版脚本的版本校验、清单生成、并发上传、失败清理与防覆盖门禁。"""

import importlib.util
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

SPEC = importlib.util.spec_from_file_location("publication", Path(__file__).with_name("release-publication.py"))
MODULE = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(MODULE)


def write_project_files(root: Path, version: str):
    (root / "package.json").write_text(json.dumps({"name": "livetype", "version": version}), encoding="utf-8")
    tauri_dir = root / "src-tauri"
    tauri_dir.mkdir(parents=True, exist_ok=True)
    (tauri_dir / "tauri.conf.json").write_text(
        json.dumps({"productName": "LiveType", "version": version}), encoding="utf-8"
    )
    (tauri_dir / "Cargo.toml").write_text(f'[package]\nname = "livetype"\nversion = "{version}"\n', encoding="utf-8")


def write_bundle_artifacts(root: Path, version: str, sig: str = "SIGNATURE_DATA"):
    paths = []
    for name, content in (
        (f"LiveType_{version}_aarch64.app.tar.gz", b"tar-bytes"),
        (f"LiveType_{version}_aarch64.app.tar.gz.sig", sig.encode("utf-8")),
        (f"LiveType_{version}_aarch64.dmg", b"dmg-bytes"),
    ):
        file_path = root / name
        file_path.write_bytes(content)
        paths.append(str(file_path))
    app_dir = root / "LiveType.app"
    app_dir.mkdir()
    paths.append(str(app_dir))
    return paths


class PublicationTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.old_cwd = Path.cwd()
        os.chdir(self.root)
        self.addCleanup(os.chdir, self.old_cwd)
        self.env = patch.dict(os.environ, {
            "GITHUB_REPOSITORY": "Voice-Wise/release",
            "GITHUB_RUN_ID": "123",
            "GITHUB_RUN_NUMBER": "45",
            "GITHUB_RUN_ATTEMPT": "2",
            "GITHUB_SHA": "b" * 40,
            "GH_TOKEN": "token",
        })
        self.env.start()
        self.addCleanup(self.env.stop)

    def test_gh_decodes_utf8_json(self):
        expected = {"body": "中文公证说明"}
        raw = json.dumps(expected, ensure_ascii=False).encode("utf-8")
        real_run = subprocess.run

        def emit_json(command, **kwargs):
            return real_run([sys.executable, "-c", f"import sys; sys.stdout.buffer.write({raw!r})"], **kwargs)

        with patch.object(MODULE.subprocess, "run", side_effect=emit_json):
            self.assertEqual(MODULE.gh("api", "test"), expected)

    def test_prepare_stable_validates_versions_and_blocks_existing_tag(self):
        write_project_files(self.root, "2.2.0")
        github_env = self.root / "github.env"
        with patch.dict(os.environ, BUILD_REF="v2.2.0", EXPECTED_VERSION="2.2.0", GITHUB_ENV=str(github_env)), \
             patch.object(MODULE, "git_head_sha", return_value="a" * 40), \
             patch.object(MODULE, "find_release", return_value=None):
            result = MODULE.prepare("Voice-Wise/release", "stable")
        self.assertEqual(result["RELEASE_VERSION"], "2.2.0")
        self.assertIn("SENTRY_RELEASE=voicewise@2.2.0", github_env.read_text(encoding="utf-8"))

        with patch.dict(os.environ, BUILD_REF="v2.2.0", EXPECTED_VERSION="2.2.0"), \
             patch.object(MODULE, "git_head_sha", return_value="a" * 40), \
             patch.object(MODULE, "find_release", return_value={"id": 9}):
            with self.assertRaisesRegex(RuntimeError, "已发布"):
                MODULE.prepare("Voice-Wise/release", "stable")

        with patch.dict(os.environ, BUILD_REF="v2.2.1"), \
             patch.object(MODULE, "git_head_sha", return_value="a" * 40):
            with self.assertRaisesRegex(RuntimeError, "不一致"):
                MODULE.prepare("Voice-Wise/release", "stable")

    def test_prepare_nightly_computes_and_patches_version(self):
        write_project_files(self.root, "2.2.0")
        with patch.object(MODULE, "git_head_sha", return_value="c" * 40):
            result = MODULE.prepare("Voice-Wise/release", "nightly")
        self.assertEqual(result["RELEASE_VERSION"], "2.2.1-nightly.1")
        self.assertEqual(result["LIVETYPE_BUILD_COMMIT_SHA"], "c" * 40)
        # prepare 阶段不修改源码文件，保证测试门禁在干净源码树运行。
        self.assertEqual(json.loads((self.root / "package.json").read_text())["version"], "2.2.0")
        MODULE.patch_version_files(result["RELEASE_VERSION"])
        self.assertEqual(json.loads((self.root / "package.json").read_text())["version"], "2.2.1-nightly.1")
        self.assertEqual(json.loads((self.root / "src-tauri/tauri.conf.json").read_text())["version"], "2.2.1-nightly.1")
        self.assertIn('version = "2.2.1-nightly.1"', (self.root / "src-tauri/Cargo.toml").read_text())

    def test_build_manifest_preserves_2_2_contract(self):
        paths = write_bundle_artifacts(self.root, "2.2.1-nightly.1", "SIG_TEXT\n")
        assets = MODULE.collect_macos_assets(paths, "2.2.1-nightly.1", "LiveType")
        manifest = MODULE.build_manifest(
            "Voice-Wise/release", "nightly", "2.2.1-nightly.1", "nightly", assets,
            source_sha="A" * 40, pub_date="2026-12-08T00:00:00Z",
        )
        self.assertEqual(manifest["version"], "2.2.1-nightly.1")
        self.assertEqual(manifest["source_commit_sha"], "a" * 40)
        self.assertEqual(manifest["platforms"]["darwin-aarch64"]["signature"], "SIG_TEXT")
        self.assertTrue(manifest["platforms"]["darwin-aarch64"]["url"].endswith("/releases/download/nightly/LiveType_2.2.1-nightly.1_darwin_aarch64.app.tar.gz"))
        self.assertTrue(manifest["installers"]["platform_installers"]["darwin-aarch64"]["url"].endswith("/releases/download/nightly/LiveType_2.2.1-nightly.1_darwin_aarch64.dmg"))

        with self.assertRaisesRegex(RuntimeError, "source_commit_sha"):
            MODULE.build_manifest("Voice-Wise/release", "nightly", "2.2.1-nightly.1", "nightly", assets, source_sha="short")

    def test_publish_nightly_uploads_all_assets_before_replacing_old_tag(self):
        version = "2.2.1-nightly.1"
        write_project_files(self.root, version)
        paths = write_bundle_artifacts(self.root, version)
        body_file = self.root / "notes.md"
        body_file.write_text("## 更新内容\n\n- 极速构建\n", encoding="utf-8")
        draft = {"id": 42, "draft": True, "tag_name": "build-nightly-123-2"}
        uploaded = {}
        api_calls = []

        def fake_api(repo, path, method="GET", payload=None):
            api_calls.append((method, path, payload))
            if method == "DELETE":
                # 必须在 4 个资产全部上传完成后才删除旧 nightly release 与 tag。
                self.assertEqual(len(uploaded), 4)
            return draft

        def fake_gh(*args):
            if args[:2] == ("release", "upload"):
                file_path = Path(args[3])
                uploaded[file_path.name] = file_path.read_bytes()

        with patch.dict(os.environ, RELEASE_VERSION=version, SOURCE_COMMIT_SHA="a" * 40,
                        TAURI_ARTIFACT_PATHS=json.dumps(paths), RELEASE_BODY_FILE=str(body_file)), \
             patch.object(MODULE, "find_release", return_value={"id": 7}), \
             patch.object(MODULE, "api", side_effect=fake_api), \
             patch.object(MODULE, "gh", side_effect=fake_gh):
            MODULE.publish("Voice-Wise/release", "nightly")

        self.assertEqual(set(uploaded), {
            f"LiveType_{version}_darwin_aarch64.app.tar.gz",
            f"LiveType_{version}_darwin_aarch64.app.tar.gz.sig",
            f"LiveType_{version}_darwin_aarch64.dmg",
            "latest.json",
        })
        self.assertEqual(uploaded[f"LiveType_{version}_darwin_aarch64.dmg"], b"dmg-bytes")
        manifest = json.loads(uploaded["latest.json"].decode("utf-8"))
        self.assertEqual(manifest["source_commit_sha"], "a" * 40)
        self.assertEqual(api_calls[0][:2], ("POST", "releases"))
        self.assertEqual(
            set(c[:2] for c in api_calls[1:3]),
            {("DELETE", "releases/7"), ("DELETE", "git/refs/tags/nightly")},
        )
        self.assertEqual(api_calls[-1][:2], ("PATCH", "releases/42"))
        self.assertEqual(api_calls[-1][2]["tag_name"], "nightly")
        self.assertEqual(api_calls[-1][2]["make_latest"], "false")
        self.assertIn("极速构建", api_calls[-1][2]["body"])

    def test_prepare_draft_reused_by_publish_without_recreating_draft(self):
        version = "2.3.1-nightly.1"
        write_project_files(self.root, version)
        paths = write_bundle_artifacts(self.root, version)
        draft_state = self.root / "draft-state.json"
        draft = {"id": 55, "draft": True, "tag_name": "build-nightly-123-2"}
        api_calls = []

        def fake_api(repo, path, method="GET", payload=None):
            api_calls.append((method, path))
            return draft

        with patch.dict(os.environ, RELEASE_VERSION=version, SOURCE_COMMIT_SHA="a" * 40,
                        TAURI_ARTIFACT_PATHS=json.dumps(paths)), \
             patch.object(MODULE, "find_release", return_value={"id": 19}), \
             patch.object(MODULE, "api", side_effect=fake_api), \
             patch.object(MODULE, "gh"):
            MODULE.prepare_draft("Voice-Wise/release", "nightly", str(draft_state))
            self.assertTrue(draft_state.is_file())
            MODULE.publish("Voice-Wise/release", "nightly", draft_state_path=str(draft_state))

        # 仅在 prepare-draft 创建一次草稿，publish 直接上传并翻牌，不再重复 POST releases。
        self.assertEqual(api_calls.count(("POST", "releases")), 1)
        self.assertEqual(api_calls[-1], ("PATCH", "releases/55"))
        self.assertFalse(draft_state.exists())

    def test_cleanup_draft_deletes_prepared_draft_and_state_file(self):
        draft_state = self.root / "draft-state.json"
        draft_state.write_text(
            json.dumps({"repo": "Voice-Wise/release", "draft_id": 77}),
            encoding="utf-8",
        )
        api_calls = []
        with patch.object(MODULE, "api", side_effect=lambda repo, path, method="GET", payload=None: api_calls.append((method, path))):
            MODULE.cleanup_draft(str(draft_state))
        self.assertEqual(api_calls, [("DELETE", "releases/77")])
        self.assertFalse(draft_state.exists())

    def test_publish_stable_verify_only_cleans_draft_and_preserves_public(self):
        version = "2.2.0"
        write_project_files(self.root, version)
        paths = write_bundle_artifacts(self.root, version)
        draft = {"id": 88, "draft": True, "tag_name": "build-stable-123-2"}
        api_calls = []

        def fake_api(repo, path, method="GET", payload=None):
            api_calls.append((method, path))
            return draft

        with patch.dict(os.environ, RELEASE_VERSION=version, TAURI_ARTIFACT_PATHS=json.dumps(paths)), \
             patch.object(MODULE, "find_release", return_value={"id": 1}), \
             patch.object(MODULE, "api", side_effect=fake_api), \
             patch.object(MODULE, "gh") as mock_gh:
            MODULE.publish("Voice-Wise/release", "stable", verify_only=True)

        self.assertEqual(api_calls, [("POST", "releases"), ("DELETE", "releases/88")])
        self.assertEqual(mock_gh.call_count, 4)

    def test_upload_failure_deletes_draft_and_keeps_public_release(self):
        version = "2.2.0"
        write_project_files(self.root, version)
        paths = write_bundle_artifacts(self.root, version)
        draft = {"id": 99, "draft": True, "tag_name": "build-stable-123-2"}
        api_calls = []

        def fake_api(repo, path, method="GET", payload=None):
            api_calls.append((method, path))
            return draft

        with patch.dict(os.environ, RELEASE_VERSION=version, TAURI_ARTIFACT_PATHS=json.dumps(paths)), \
             patch.object(MODULE, "find_release", return_value=None), \
             patch.object(MODULE, "api", side_effect=fake_api), \
             patch.object(MODULE, "gh", side_effect=subprocess.CalledProcessError(1, "gh", stderr="timeout")), \
             patch.object(MODULE.time, "sleep"):
            with self.assertRaises(subprocess.CalledProcessError):
                MODULE.publish("Voice-Wise/release", "stable")

        self.assertEqual(api_calls, [("POST", "releases"), ("DELETE", "releases/99")])

    def test_find_release_propagates_non_404_errors(self):
        for status in (404, 403, 500):
            with self.subTest(status=status), patch.object(
                MODULE, "api", side_effect=subprocess.CalledProcessError(1, "gh", stderr=f"HTTP {status}")
            ):
                if status == 404:
                    self.assertIsNone(MODULE.find_release("Voice-Wise/release", "nightly"))
                else:
                    with self.assertRaises(subprocess.CalledProcessError):
                        MODULE.find_release("Voice-Wise/release", "nightly")


if __name__ == "__main__":
    unittest.main()
