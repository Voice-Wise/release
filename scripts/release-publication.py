#!/usr/bin/env python3
"""纯 macOS (darwin-aarch64) 发版脚本：准备版本元数据、生成更新清单、并发上传资产并原子发布。"""

import argparse
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import time
import tomllib
from urllib.parse import quote

REQUIRED_EXTENSIONS = (".app.tar.gz.sig", ".app.tar.gz", ".dmg")
STABLE_TAG_RE = re.compile(r"v\d+\.\d+\.\d+")
SHA40_RE = re.compile(r"[0-9a-f]{40}")


def gh(*args, payload=None):
    command = ["gh", *args]
    if payload is not None:
        command += ["--input", "-"]
    result = subprocess.run(
        command,
        input=json.dumps(payload) if payload is not None else None,
        encoding="utf-8",
        capture_output=True,
        check=True,
    )
    if args[0] == "api" and result.stdout.strip():
        return json.loads(result.stdout)
    return result.stdout.strip() or None


def api(repo, path, method="GET", payload=None):
    return gh("api", f"repos/{repo}/{path}", "--method", method, payload=payload)


def retry_request(operation):
    # 仅重试 GitHub 网络/接口瞬时失败，绝不重跑编译、签名或公证。
    for attempt in range(3):
        try:
            return operation()
        except subprocess.CalledProcessError as error:
            print(error.stderr or str(error), file=sys.stderr, flush=True)
            if attempt == 2:
                raise
            print(f"GitHub 请求失败，重试 {attempt + 1}/2", flush=True)
            time.sleep(2)


def find_release(repo, tag):
    # 仅 404 视为不存在，网络/权限错误必须向上抛出。
    try:
        return api(repo, f"releases/tags/{quote(tag, safe='')}")
    except subprocess.CalledProcessError as error:
        if "HTTP 404" in (error.stderr or ""):
            return None
        raise


def git_head_sha():
    sha = subprocess.check_output(["git", "rev-parse", "HEAD"], encoding="utf-8").strip().lower()
    if not SHA40_RE.fullmatch(sha):
        raise RuntimeError(f"无效的源码 commit SHA：{sha}")
    return sha


def patch_version_files(version):
    for rel_path in ("package.json", "src-tauri/tauri.conf.json"):
        path = Path(rel_path)
        data = json.loads(path.read_text(encoding="utf-8"))
        data["version"] = version
        path.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    cargo_path = Path("src-tauri/Cargo.toml")
    patched, count = re.subn(
        r'^(version\s*=\s*")[^"]+(")',
        rf"\g<1>{version}\g<2>",
        cargo_path.read_text(encoding="utf-8"),
        count=1,
        flags=re.MULTILINE,
    )
    if count != 1:
        raise RuntimeError("未能更新 src-tauri/Cargo.toml 中的版本号")
    cargo_path.write_text(patched, encoding="utf-8")


def prepare(repo, channel, *, verify_only=False):
    source_sha = git_head_sha()
    if channel == "stable":
        tag = os.environ.get("BUILD_REF", "").strip()
        if not STABLE_TAG_RE.fullmatch(tag):
            raise RuntimeError(f"正式版标签必须匹配 vX.Y.Z，实际为：{tag}")
        version = tag.removeprefix("v")
        expected = os.environ.get("EXPECTED_VERSION", "").strip()
        if expected and expected != version:
            raise RuntimeError(f"输入版本 {expected} 与标签 {tag} 不一致")
        versions = {
            "package.json": json.loads(Path("package.json").read_text(encoding="utf-8"))["version"],
            "src-tauri/tauri.conf.json": json.loads(Path("src-tauri/tauri.conf.json").read_text(encoding="utf-8"))["version"],
            "src-tauri/Cargo.toml": tomllib.loads(Path("src-tauri/Cargo.toml").read_text(encoding="utf-8"))["package"]["version"],
        }
        mismatch = {k: v for k, v in versions.items() if v != version}
        if mismatch:
            detail = ", ".join(f"{k}={v}" for k, v in mismatch.items())
            raise RuntimeError(f"版本号与标签 {tag} 不一致：{detail}")
        if not verify_only and repo and os.environ.get("GH_TOKEN"):
            if find_release(repo, tag):
                raise RuntimeError(f"正式版本 {tag} 已发布，提前中止避免重复构建")
    else:
        base = json.loads(Path("package.json").read_text(encoding="utf-8")).get("version", "").strip()
        if not re.fullmatch(r"\d+\.\d+\.\d+", base):
            raise RuntimeError(f"package.json 版本号格式无效：{base}")
        major, minor, patch = (int(part) for part in base.split("."))
        version = f"{major}.{minor}.{patch + 1}-nightly.1"

    run_number = os.environ.get("GITHUB_RUN_NUMBER", "0")
    run_attempt = os.environ.get("GITHUB_RUN_ATTEMPT", "1")
    sentry_release = f"voicewise@{version}"
    sentry_dist = f"{channel}-{run_number}-{run_attempt}"
    env_updates = {
        "RELEASE_VERSION": version,
        "SOURCE_COMMIT_SHA": source_sha,
        "SENTRY_RELEASE": sentry_release,
        "SENTRY_DIST": sentry_dist,
        "VITE_SENTRY_RELEASE": sentry_release,
        "VITE_SENTRY_DIST": sentry_dist,
    }
    if channel == "nightly":
        env_updates["LIVETYPE_BUILD_COMMIT_SHA"] = source_sha

    if github_env := os.environ.get("GITHUB_ENV"):
        with open(github_env, "a", encoding="utf-8") as stream:
            for key, value in env_updates.items():
                stream.write(f"{key}={value}\n")
    print(f"Prepare OK ({channel}): version={version}, sha={source_sha}", flush=True)
    return env_updates


def collect_macos_assets(artifact_paths, version, product_name):
    by_ext = {}
    for raw in artifact_paths:
        path = Path(raw)
        if path.is_dir() and path.suffix == ".app":
            continue
        ext = next((item for item in REQUIRED_EXTENSIONS if path.name.endswith(item)), None)
        if not ext or not path.is_file():
            raise RuntimeError(f"缺少或不支持的 macOS 构建资产：{path}")
        if ext in by_ext:
            raise RuntimeError(f"检测到重复后缀资产：{ext}")
        by_ext[ext] = (path, f"{product_name}_{version}_darwin_aarch64{ext}")
    missing = [ext for ext in REQUIRED_EXTENSIONS if ext not in by_ext]
    if missing:
        raise RuntimeError(f"缺少必需的 macOS 构建资产：{', '.join(missing)}")
    return by_ext


def build_manifest(repo, tag, version, channel, assets_by_ext, *, source_sha="", pub_date=None):
    sig_path, _ = assets_by_ext[".app.tar.gz.sig"]
    signature = sig_path.read_text(encoding="utf-8").strip()
    if not signature:
        raise RuntimeError("更新包签名为空")
    if channel == "nightly":
        source_sha = source_sha.strip().lower()
        if not SHA40_RE.fullmatch(source_sha):
            raise RuntimeError("Nightly 更新清单缺少合法的 40 位 source_commit_sha")

    _, updater_name = assets_by_ext[".app.tar.gz"]
    _, dmg_name = assets_by_ext[".dmg"]
    base_download = f"https://github.com/{repo}/releases/download/{quote(tag, safe='')}"
    release_url = f"https://github.com/{repo}/releases/tag/{quote(tag, safe='')}"
    channel_label = "Stable" if channel == "stable" else "Nightly"
    manifest = {
        "version": version,
        "pub_date": pub_date or datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "platforms": {
            "darwin-aarch64": {
                "signature": signature,
                "url": f"{base_download}/{quote(updater_name, safe='')}",
            }
        },
        "installers": {
            "platform_installers": {
                "darwin-aarch64": {
                    "url": f"{base_download}/{quote(dmg_name, safe='')}",
                }
            }
        },
        "notes": f"VoiceWise v{version}（{channel_label}）\n\n更新说明请查看：{release_url}",
    }
    if source_sha:
        manifest["source_commit_sha"] = source_sha
    return manifest


def draft_tag(channel):
    return f"build-{channel}-{os.environ['GITHUB_RUN_ID']}-{os.environ['GITHUB_RUN_ATTEMPT']}"


def read_release_body():
    body_file = os.environ.get("RELEASE_BODY_FILE", "").strip()
    if body_file and Path(body_file).is_file():
        return Path(body_file).read_text(encoding="utf-8")
    return os.environ.get("RELEASE_BODY", "")


def upload_one_asset(repo, tag_name, source_path, target_name):
    # 通过同盘硬链接保持签名字节完全不变，避免复制大文件。
    with tempfile.TemporaryDirectory(dir=source_path.parent) as temp_dir:
        staged = Path(temp_dir) / target_name
        os.link(source_path, staged)
        retry_request(
            lambda: gh("release", "upload", tag_name, str(staged), "--repo", repo, "--clobber")
        )
    print(f"已上传：{target_name}", flush=True)


def publish(repo, channel, *, verify_only=False):
    version = os.environ["RELEASE_VERSION"].strip()
    tag = "nightly" if channel == "nightly" else f"v{version}"
    config = json.loads(Path("src-tauri/tauri.conf.json").read_text(encoding="utf-8"))
    if config["version"] != version:
        raise RuntimeError(f"构建版本 {config['version']} 与发布版本 {version} 不一致")

    assets_by_ext = collect_macos_assets(
        json.loads(os.environ["TAURI_ARTIFACT_PATHS"]), version, config["productName"]
    )
    old = find_release(repo, tag)
    if old and channel == "stable" and not verify_only:
        raise RuntimeError(f"正式版本 {tag} 已发布，拒绝覆盖")

    source_sha = os.environ.get("SOURCE_COMMIT_SHA", "")
    manifest = build_manifest(repo, tag, version, channel, assets_by_ext, source_sha=source_sha)
    body = read_release_body()
    draft = retry_request(
        lambda: api(repo, "releases", "POST", {
            "tag_name": draft_tag(channel),
            "target_commitish": os.environ["GITHUB_SHA"],
            "name": f"VoiceWise {'Nightly ' if channel == 'nightly' else 'v'}{version}",
            "body": body,
            "draft": True,
            "prerelease": channel == "nightly",
            "make_latest": "false",
        })
    )
    published = False
    try:
        with tempfile.TemporaryDirectory() as manifest_dir:
            manifest_path = Path(manifest_dir) / "latest.json"
            manifest_path.write_text(json.dumps(manifest, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
            uploads = [*assets_by_ext.values(), (manifest_path, "latest.json")]
            with ThreadPoolExecutor(max_workers=len(uploads)) as pool:
                futures = [
                    pool.submit(upload_one_asset, repo, draft["tag_name"], src, name)
                    for src, name in uploads
                ]
                for future in futures:
                    future.result()

        if verify_only:
            print("构建资产和更新清单验证通过；保留公开版本，清理私有草稿。", flush=True)
            return

        if old:
            gh("release", "delete", tag, "--repo", repo, "--yes", "--cleanup-tag")
        publication = {
            "tag_name": tag,
            "draft": False,
            "make_latest": "false" if channel == "nightly" else "true",
        }
        if body:
            publication["body"] = body
        retry_request(lambda: api(repo, f"releases/{draft['id']}", "PATCH", publication))
        published = True
        print(f"已公开发布：{tag} ({version})", flush=True)
    finally:
        if not published:
            try:
                api(repo, f"releases/{draft['id']}", "DELETE")
            except Exception as cleanup_error:  # noqa: BLE001
                print(f"::warning::清理未发布草稿 {draft['id']} 失败：{cleanup_error}", file=sys.stderr, flush=True)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("action", choices=["prepare", "patch-version", "publish"])
    parser.add_argument("--channel", required=True, choices=["nightly", "stable"])
    args = parser.parse_args()
    repo = os.environ.get("GITHUB_REPOSITORY", "")
    verify_only = os.environ.get("RELEASE_VERIFY_ONLY", "").lower() == "true"
    if args.action == "prepare":
        prepare(repo, args.channel, verify_only=verify_only)
    elif args.action == "patch-version":
        if args.channel == "nightly":
            patch_version_files(os.environ["RELEASE_VERSION"].strip())
    else:
        publish(repo, args.channel, verify_only=verify_only)


if __name__ == "__main__":
    main()
