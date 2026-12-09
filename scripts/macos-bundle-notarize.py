#!/usr/bin/env python3
"""纯 macOS 构建、快速 DMG 打包、Developer ID 签名、Apple 公证空窗并发与双 Staple 校验脚本。"""

import argparse
from concurrent.futures import ThreadPoolExecutor
import json
import os
from pathlib import Path
import plistlib
import signal
import subprocess
import sys
import tempfile
import time


NOTARY_SENSITIVE_FLAGS = {"--password"}
DEFAULT_SMOKE_LAUNCH_SECONDS = 5.5


def log(message):
    print(f"[macos-bundle-notarize] {message}", flush=True)


def run_cmd(command, *, env=None, capture=False, redact_flags=None):
    redact = set(redact_flags or ())
    pretty = []
    skip_next = False
    for part in command:
        if skip_next:
            pretty.append("***")
            skip_next = False
            continue
        pretty.append(str(part))
        if part in redact:
            skip_next = True
    log(f"$ {' '.join(pretty)}")
    result = subprocess.run(
        [str(part) for part in command],
        env=env,
        stdin=subprocess.DEVNULL,
        capture_output=capture,
        text=True,
    )
    if result.returncode != 0:
        if capture:
            if result.stdout:
                print(result.stdout, file=sys.stderr, flush=True)
            if result.stderr:
                print(result.stderr, file=sys.stderr, flush=True)
        raise subprocess.CalledProcessError(
            result.returncode, pretty, output=result.stdout, stderr=result.stderr
        )
    return result


def resolve_bundle_root(target):
    target_dir = os.environ.get("CARGO_TARGET_DIR", "").strip()
    base = Path(target_dir) if target_dir else Path("src-tauri/target")
    return base / target / "release" / "bundle"


def read_tauri_config():
    config = json.loads(Path("src-tauri/tauri.conf.json").read_text(encoding="utf-8"))
    return config["productName"], config["version"]


def build_signed_app(target, product_name):
    """仅编译 Rust Release 与签名 .app，跳过重复前端构建、Tauri 内置慢 DMG 及过早 updater 打包。"""
    build_env = os.environ.copy()
    for key in (
        "APPLE_ID",
        "APPLE_PASSWORD",
        "APPLE_TEAM_ID",
        "APPLE_API_KEY",
        "APPLE_API_ISSUER",
        "APPLE_API_KEY_PATH",
        "TAURI_SIGNING_PRIVATE_KEY",
        "TAURI_SIGNING_PRIVATE_KEY_PASSWORD",
    ):
        build_env.pop(key, None)

    override_config = json.dumps(
        {
            "build": {"beforeBuildCommand": ""},
            "bundle": {"createUpdaterArtifacts": False},
        },
        separators=(",", ":"),
    )
    t0 = time.monotonic()
    run_cmd(
        [
            "bun",
            "run",
            "tauri",
            "build",
            "--target",
            target,
            "--bundles",
            "app",
            "--ci",
            "--config",
            override_config,
        ],
        env=build_env,
    )
    app_path = resolve_bundle_root(target) / "macos" / f"{product_name}.app"
    if not app_path.is_dir():
        raise RuntimeError(f"未找到 Tauri 构建生成的 .app：{app_path}")
    run_cmd(["codesign", "--verify", "--deep", "--strict", str(app_path)])
    log(f".app 编译与签名完成，耗时 {time.monotonic() - t0:.2f}s：{app_path}")
    return app_path


def create_fast_dmg(app_path, dmg_path, volume_name, signing_identity):
    """生成带 /Applications 软链接的标准 .dmg，优先使用 macOS 原生 diskutil（~1.6s），旧系统自动回退 hdiutil。"""
    t0 = time.monotonic()
    dmg_path.parent.mkdir(parents=True, exist_ok=True)
    dmg_path.unlink(missing_ok=True)

    with tempfile.TemporaryDirectory(prefix="vw-dmg-stage-", dir=dmg_path.parent) as temp_dir:
        stage_dir = Path(temp_dir) / "stage"
        stage_dir.mkdir()
        run_cmd(["ditto", str(app_path), str(stage_dir / app_path.name)])
        os.symlink("/Applications", stage_dir / "Applications")

        diskutil_cmd = [
            "diskutil",
            "image",
            "create",
            "from",
            "--format",
            "ULMO",
            "--volumeName",
            volume_name,
            str(stage_dir),
            str(dmg_path),
        ]
        probe = subprocess.run(
            diskutil_cmd,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
        )
        if probe.returncode != 0:
            # 托管 macOS 14/15 runner 无 diskutil image create 子命令时，回退到标准 hdiutil create。
            dmg_path.unlink(missing_ok=True)
            log(f"diskutil 快速打包不可用（rc={probe.returncode}），回退至 hdiutil create")
            run_cmd(
                [
                    "hdiutil",
                    "create",
                    "-volname",
                    volume_name,
                    "-srcfolder",
                    str(stage_dir),
                    "-ov",
                    "-fs",
                    "HFS+",
                    "-format",
                    "ULMO",
                    str(dmg_path),
                ]
            )

    if not dmg_path.is_file():
        raise RuntimeError(f"DMG 产物生成失败：{dmg_path}")
    run_cmd(
        [
            "codesign",
            "--force",
            "--sign",
            signing_identity,
            "--timestamp",
            str(dmg_path),
        ]
    )
    run_cmd(["codesign", "--verify", "--verbose=2", str(dmg_path)])
    size_mb = dmg_path.stat().st_size / 1024 / 1024
    log(f"快速 DMG 打包与签名完成，耗时 {time.monotonic() - t0:.2f}s，体积 {size_mb:.2f} MB")


def submit_notarization(dmg_path, *, apple_id, apple_password, apple_team_id):
    """提交签名 DMG 到 Apple 公证并同步等待结果；对 .dmg 的公证会递归校验并签发内部 .app 票据。"""
    t0 = time.monotonic()
    result = run_cmd(
        [
            "xcrun",
            "notarytool",
            "submit",
            str(dmg_path),
            "--apple-id",
            apple_id,
            "--password",
            apple_password,
            "--team-id",
            apple_team_id,
            "--wait",
            "--output-format",
            "json",
        ],
        capture=True,
        redact_flags=NOTARY_SENSITIVE_FLAGS,
    )
    payload = json.loads(result.stdout)
    submission_id = payload.get("id", "")
    status = payload.get("status", "")
    log(f"Apple 公证结束：status={status}, id={submission_id}, 耗时 {time.monotonic() - t0:.2f}s")
    if status != "Accepted":
        if submission_id:
            try:
                detail = run_cmd(
                    [
                        "xcrun",
                        "notarytool",
                        "log",
                        submission_id,
                        "--apple-id",
                        apple_id,
                        "--password",
                        apple_password,
                        "--team-id",
                        apple_team_id,
                    ],
                    capture=True,
                    redact_flags=NOTARY_SENSITIVE_FLAGS,
                )
                print(detail.stdout, file=sys.stderr, flush=True)
            except Exception as log_err:  # noqa: BLE001
                print(f"::warning::读取公证诊断日志失败：{log_err}", file=sys.stderr, flush=True)
        raise RuntimeError(f"Apple 公证未通过：status={status}, id={submission_id}")
    return payload


def staple_and_validate(target_path):
    """装订 Apple 公证票据并强校验；对 CloudKit 同步极短延迟提供最多 3 次短重试。"""
    last_error = None
    for attempt in range(3):
        try:
            run_cmd(["xcrun", "stapler", "staple", str(target_path)])
            run_cmd(["xcrun", "stapler", "validate", str(target_path)])
            return
        except subprocess.CalledProcessError as error:
            last_error = error
            if attempt < 2:
                log(f"stapler 重试 {attempt + 1}/2：{target_path.name}")
                time.sleep(2)
    raise last_error


def resolve_app_executable(app_path):
    """解析 .app 包内主可执行文件路径，优先读取 Info.plist 的 CFBundleExecutable。"""
    executable_name = "livetype"
    info_plist = app_path / "Contents" / "Info.plist"
    if info_plist.is_file():
        plist_data = plistlib.loads(info_plist.read_bytes())
        candidate = str(plist_data.get("CFBundleExecutable", "")).strip()
        if candidate:
            executable_name = candidate
    exe_path = app_path / "Contents" / "MacOS" / executable_name
    if not exe_path.is_file():
        raise RuntimeError(f"未找到 .app 主可执行文件：{exe_path}")
    return exe_path


def list_diagnostic_reports(executable_name, report_dirs=None):
    """列举 macOS DiagnosticReports 中与目标可执行文件相关的崩溃日志路径。"""
    dirs = (
        [Path(d) for d in report_dirs]
        if report_dirs is not None
        else [
            Path.home() / "Library" / "Logs" / "DiagnosticReports",
            Path("/Library/Logs/DiagnosticReports"),
        ]
    )
    prefix = executable_name.lower()
    matched = set()
    for directory in dirs:
        if not directory.is_dir():
            continue
        for entry in directory.iterdir():
            lower_name = entry.name.lower()
            if (
                entry.is_file()
                and lower_name.endswith((".ips", ".crash"))
                and (lower_name.startswith(f"{prefix}-") or lower_name.startswith(f"{prefix}_"))
            ):
                matched.add(entry)
    return matched


def read_tail_text(path, max_chars=1200):
    if not path.is_file():
        return ""
    content = path.read_text(encoding="utf-8", errors="replace").strip()
    return content[-max_chars:] if len(content) > max_chars else content


def smoke_test_app_launch(app_path, *, duration_seconds=DEFAULT_SMOKE_LAUNCH_SECONDS, report_dirs=None):
    """在完全隔离的临时 HOME/TMPDIR 中启动真实签名公证后的 .app，强断言持续存活且无新崩溃报告。"""
    exe_path = resolve_app_executable(app_path)
    before_reports = list_diagnostic_reports(exe_path.name, report_dirs=report_dirs)
    t0 = time.monotonic()

    with tempfile.TemporaryDirectory(prefix="vw-app-smoke-") as temp_dir:
        temp_root = Path(temp_dir)
        smoke_home = temp_root / "home"
        smoke_tmp = temp_root / "tmp"
        smoke_home.mkdir()
        smoke_tmp.mkdir()

        smoke_env = os.environ.copy()
        smoke_env["HOME"] = str(smoke_home)
        smoke_env["LIVETYPE_TEST_HOME_DIR"] = str(smoke_home)
        smoke_env["TMPDIR"] = str(smoke_tmp)
        smoke_env["RUST_BACKTRACE"] = "1"

        log(
            f"开始真机 .app 隔离启动冒烟（要求持续存活 {duration_seconds:.1f}s）："
            f"{exe_path}（HOME={smoke_home}）"
        )
        proc = subprocess.Popen(
            [str(exe_path)],
            env=smoke_env,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )

        survived = False
        stdout_text = ""
        stderr_text = ""
        try:
            stdout_text, stderr_text = proc.communicate(timeout=duration_seconds)
        except subprocess.TimeoutExpired:
            survived = True
            proc.terminate()
            try:
                stdout_text, stderr_text = proc.communicate(timeout=5)
            except subprocess.TimeoutExpired:
                proc.kill()
                stdout_text, stderr_text = proc.communicate()

        elapsed = time.monotonic() - t0
        app_log_tail = read_tail_text(smoke_home / ".livetype" / "logs" / "latest.jsonl")
        if duration_seconds >= 1.0:
            time.sleep(0.2)
        new_reports = sorted(
            list_diagnostic_reports(exe_path.name, report_dirs=report_dirs) - before_reports
        )

        if not survived:
            rc = proc.returncode
            if rc is not None and rc < 0:
                try:
                    sig_name = signal.Signals(-rc).name
                except ValueError:
                    sig_name = f"SIG{-rc}"
                reason = f"进程被信号终止（{sig_name}, rc={rc}）"
            elif rc == 0:
                reason = "进程在冒烟窗口内提前以 exit(0) 退出（可能发生单实例冲突或启动异常）"
            else:
                reason = f"进程在冒烟窗口内异常退出（rc={rc}）"

            details = [f"真机 .app 隔离启动冒烟失败（存活 {elapsed:.2f}s < {duration_seconds:.1f}s）：{reason}"]
            if new_reports:
                details.append("新增崩溃报告：" + ", ".join(str(p) for p in new_reports))
            if stderr_text and stderr_text.strip():
                details.append("stderr:\n" + stderr_text.strip()[-1200:])
            if stdout_text and stdout_text.strip():
                details.append("stdout:\n" + stdout_text.strip()[-800:])
            if app_log_tail:
                details.append("latest.jsonl:\n" + app_log_tail)
            raise RuntimeError("\n".join(details))

        if new_reports:
            raise RuntimeError(
                "真机 .app 隔离启动冒烟检测到新增崩溃报告："
                + ", ".join(str(p) for p in new_reports)
            )

        log(
            f"真机 .app 隔离启动冒烟通过：持续存活 {duration_seconds:.1f}s（总耗时 {elapsed:.2f}s），"
            f"已优雅回收且无新增 DiagnosticReports 崩溃日志"
        )
        if app_log_tail:
            startup_lines = [
                line
                for line in app_log_tail.splitlines()
                if "app.setup" in line or "background_warmup_done" in line
            ]
            if startup_lines:
                log(f"启动冒烟关键日志：{startup_lines[-1]}")


def build_updater_archive_and_sig(app_path):
    """在 .app 装订公证票据后生成 Tauri Updater 所需的 .app.tar.gz 与 minisign .sig。"""
    tar_gz_path = app_path.parent / f"{app_path.name}.tar.gz"
    sig_path = app_path.parent / f"{app_path.name}.tar.gz.sig"
    tar_gz_path.unlink(missing_ok=True)
    sig_path.unlink(missing_ok=True)

    tar_env = os.environ.copy()
    tar_env["COPYFILE_DISABLE"] = "1"
    run_cmd(
        ["tar", "-czf", str(tar_gz_path), "-C", str(app_path.parent), app_path.name],
        env=tar_env,
    )

    private_key = os.environ.get("TAURI_SIGNING_PRIVATE_KEY", "").strip()
    if not private_key:
        raise RuntimeError("缺少 TAURI_SIGNING_PRIVATE_KEY，无法生成更新包签名")
    sign_env = {k: v for k, v in os.environ.items() if not k.startswith("TAURI_")}
    sign_env["TAURI_PRIVATE_KEY"] = private_key
    password = os.environ.get("TAURI_SIGNING_PRIVATE_KEY_PASSWORD", "")
    if password:
        sign_env["TAURI_PRIVATE_KEY_PASSWORD"] = password

    run_cmd(["bun", "run", "tauri", "signer", "sign", str(tar_gz_path)], env=sign_env)
    if not sig_path.is_file() or not sig_path.read_text(encoding="utf-8").strip():
        raise RuntimeError(f"更新签名文件缺失或为空：{sig_path}")
    return tar_gz_path, sig_path


def spawn_background_task(command, log_path, *, env=None):
    log_path.parent.mkdir(parents=True, exist_ok=True)
    stream = log_path.open("w", encoding="utf-8")
    proc = subprocess.Popen(
        [str(part) for part in command],
        env=env,
        stdin=subprocess.DEVNULL,
        stdout=stream,
        stderr=subprocess.STDOUT,
    )
    return proc, stream, log_path


def finish_background_task(name, handle):
    proc, stream, log_path = handle
    rc = proc.wait()
    stream.close()
    content = log_path.read_text(encoding="utf-8") if log_path.is_file() else ""
    if content:
        print(f"--- [{name}] ---\n{content.rstrip()}\n--- [/{name}] ---", flush=True)
    return rc


def cleanup_draft_if_needed(release_tools_dir, channel, draft_state_file):
    if not draft_state_file or not draft_state_file.is_file():
        return
    try:
        subprocess.run(
            [
                sys.executable,
                str(release_tools_dir / "scripts/release-publication.py"),
                "cleanup-draft",
                "--channel",
                channel,
                "--draft-state",
                str(draft_state_file),
            ],
            stdin=subprocess.DEVNULL,
            check=False,
        )
    except Exception as error:  # noqa: BLE001
        print(f"::warning::清理预建草稿失败：{error}", file=sys.stderr, flush=True)


def write_github_output(artifact_paths):
    serialized = json.dumps([str(p) for p in artifact_paths], ensure_ascii=False)
    if output_path := os.environ.get("GITHUB_OUTPUT"):
        with open(output_path, "a", encoding="utf-8") as stream:
            stream.write(f"artifactPaths={serialized}\n")
    return serialized


def execute(args):
    release_tools_dir = Path(args.release_tools_dir)
    runner_temp = Path(os.environ.get("RUNNER_TEMP", tempfile.gettempdir()))
    draft_state_file = Path(args.draft_state) if args.draft_state else None

    product_name, config_version = read_tauri_config()
    release_version = os.environ.get("RELEASE_VERSION", "").strip() or config_version
    if config_version != release_version:
        raise RuntimeError(f"tauri.conf.json 版本 {config_version} 与 RELEASE_VERSION {release_version} 不一致")

    signing_identity = os.environ["APPLE_SIGNING_IDENTITY"]
    apple_id = os.environ["APPLE_ID"]
    apple_password = os.environ["APPLE_PASSWORD"]
    apple_team_id = os.environ["APPLE_TEAM_ID"]

    # 1. 构建并签名 .app
    app_path = build_signed_app(args.target, product_name)

    # 2. 快速制作带 /Applications 软链接的 .dmg 并 Developer ID 签名
    dmg_path = resolve_bundle_root(args.target) / "dmg" / f"{product_name}_{release_version}_aarch64.dmg"
    create_fast_dmg(app_path, dmg_path, product_name, signing_identity)

    # 3. 进入 Apple 公证（~26s 空窗）：同步在后台并发上传 Sentry sourcemaps 与预建 GitHub Release Draft
    bg_tasks = {}
    succeeded = False
    try:
        if not args.verify_only and os.environ.get("SENTRY_AUTH_TOKEN"):
            bg_tasks["sentry"] = spawn_background_task(
                ["bash", str(release_tools_dir / "scripts/upload-sentry-release-assets.sh")],
                runner_temp / "sentry.log",
            )
        if draft_state_file is not None and os.environ.get("GH_TOKEN"):
            bg_tasks["draft"] = spawn_background_task(
                [
                    sys.executable,
                    str(release_tools_dir / "scripts/release-publication.py"),
                    "prepare-draft",
                    "--channel",
                    args.channel,
                    "--draft-state",
                    str(draft_state_file),
                ],
                runner_temp / "draft-prepare.log",
            )

        submit_notarization(
            dmg_path,
            apple_id=apple_id,
            apple_password=apple_password,
            apple_team_id=apple_team_id,
        )

        # 4. 公证通过瞬间，双线程并发完成 .dmg staple+validate 与 .app staple+validate+tar.gz+sig
        t_post = time.monotonic()

        def finalize_app_updater():
            staple_and_validate(app_path)
            return build_updater_archive_and_sig(app_path)

        with ThreadPoolExecutor(max_workers=2) as pool:
            dmg_future = pool.submit(staple_and_validate, dmg_path)
            updater_future = pool.submit(finalize_app_updater)
            dmg_future.result()
            tar_gz_path, sig_path = updater_future.result()

        log(f"双 Staple 校验与更新包签名完成，耗时 {time.monotonic() - t_post:.2f}s")

        # 5. 真机 .app 隔离启动冒烟验收：强断言签名公证后的真实产物持续存活且无崩溃
        smoke_test_app_launch(app_path)

        # 6. 收口公证空窗期间的后台并发任务
        failed_tasks = []
        for task_name, handle in bg_tasks.items():
            rc = finish_background_task(task_name, handle)
            if rc != 0:
                failed_tasks.append(f"{task_name}(rc={rc})")
        bg_tasks.clear()
        if failed_tasks:
            raise RuntimeError(f"公证空窗后台并发任务失败：{', '.join(failed_tasks)}")

        artifacts = [dmg_path, app_path, tar_gz_path, sig_path]
        write_github_output(artifacts)
        log("全部 macOS 签名公证产物已就绪。")
        succeeded = True
        return artifacts
    finally:
        # 无论异常退出还是失败，均先等待后台任务退出并清理未使用的私有草稿。
        for task_name, handle in list(bg_tasks.items()):
            try:
                finish_background_task(task_name, handle)
            except Exception:  # noqa: BLE001
                pass
        if not succeeded:
            cleanup_draft_if_needed(release_tools_dir, args.channel, draft_state_file)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--channel", required=True, choices=["nightly", "stable"])
    parser.add_argument("--target", default="aarch64-apple-darwin")
    parser.add_argument("--release-tools-dir", default=".release-tools")
    parser.add_argument("--draft-state", default="")
    parser.add_argument("--verify-only", action="store_true")
    args = parser.parse_args()
    try:
        execute(args)
    except Exception as error:
        print(f"macOS 构建/公证失败：{error}", file=sys.stderr, flush=True)
        sys.exit(1)


if __name__ == "__main__":
    main()
