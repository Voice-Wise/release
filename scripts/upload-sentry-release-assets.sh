#!/usr/bin/env bash
# 上传 macOS 构建的前端 sourcemap 到 Sentry，优先读取 dist-sourcemaps 并兼容回退 dist，CLI 复用到本地持久工具目录。
set -euo pipefail

readonly SENTRY_ORG="dododoai"
readonly SENTRY_JS_PROJECT="livetype-js"
readonly SENTRY_RUST_PROJECT="livetype-rust"
readonly SENTRY_CLI_VERSION="3.8.0"
readonly SENTRY_CLI_SHA256="2c26914636c47ab9bf9e710484ad7b44d371cbec8bd29cafb36b3cf877bf4285"

: "${SENTRY_AUTH_TOKEN:?SENTRY_AUTH_TOKEN 未设置}"
: "${SENTRY_RELEASE:?SENTRY_RELEASE 未设置}"
: "${SENTRY_DIST:?SENTRY_DIST 未设置}"

has_files() {
  local dir="$1"
  local pattern="$2"
  [[ -d "$dir" ]] && find "$dir" -type f -name "$pattern" -print -quit 2>/dev/null | grep -q .
}

if [[ -n "${SENTRY_SOURCEMAP_DIR:-}" ]]; then
  sourcemap_dir="${SENTRY_SOURCEMAP_DIR}"
elif has_files "dist-sourcemaps" '*.map'; then
  sourcemap_dir="dist-sourcemaps"
else
  sourcemap_dir="dist"
fi

bundle_dir="${SENTRY_BUNDLE_DIR:-dist}"
SENTRY_TOOL_DIR="${VOICEWISE_RUNNER_ROOT:-${RUNNER_TEMP:-/tmp}}/tools/sentry-${SENTRY_CLI_VERSION}"
export PATH="${SENTRY_TOOL_DIR}:${PATH}"

if ! command -v sentry-cli >/dev/null 2>&1; then
  mkdir -p "$SENTRY_TOOL_DIR"
  sentry_download="$SENTRY_TOOL_DIR/sentry-cli.download"
  curl --fail --silent --show-error --location --retry 3 \
    "https://github.com/getsentry/sentry-cli/releases/download/${SENTRY_CLI_VERSION}/sentry-cli-Darwin-universal" \
    --output "$sentry_download"
  python3 - "$sentry_download" "$SENTRY_CLI_SHA256" <<'PY'
import hashlib, sys
from pathlib import Path
if hashlib.sha256(Path(sys.argv[1]).read_bytes()).hexdigest() != sys.argv[2]:
    raise SystemExit("Sentry CLI 下载校验失败")
PY
  chmod +x "$sentry_download"
  mv "$sentry_download" "$SENTRY_TOOL_DIR/sentry-cli"
fi

if ! has_files "${sourcemap_dir}" '*.map'; then
  echo "构建缺少必须上传的前端 sourcemap：${sourcemap_dir}" >&2
  exit 1
fi

staging_dir=""
cleanup_staging() {
  if [[ -n "${staging_dir}" && -d "${staging_dir}" ]]; then
    rm -rf "${staging_dir}"
  fi
}
trap cleanup_staging EXIT

upload_dir="${sourcemap_dir}"
# 分离 dist-sourcemaps 与 dist 时，在临时目录按原相对路径合并 JS 与 .map，保持 hidden sourcemap 完整关联。
if [[ "${sourcemap_dir}" != "${bundle_dir}" ]] && has_files "${bundle_dir}" '*.js'; then
  staging_dir="$(mktemp -d "${RUNNER_TEMP:-/tmp}/sentry-sourcemaps.XXXXXX")"
  cp -R "${bundle_dir}/." "${staging_dir}/"
  cp -R "${sourcemap_dir}/." "${staging_dir}/"
  upload_dir="${staging_dir}"
fi

if ! sentry-cli releases --org "${SENTRY_ORG}" info "${SENTRY_RELEASE}" >/dev/null 2>&1; then
  sentry-cli releases --org "${SENTRY_ORG}" new "${SENTRY_RELEASE}" \
    -p "${SENTRY_JS_PROJECT}" \
    -p "${SENTRY_RUST_PROJECT}" || \
    sentry-cli releases --org "${SENTRY_ORG}" info "${SENTRY_RELEASE}" >/dev/null
fi

# Sentry 的虚拟 URL 前缀需要保留字面的 ~，不能展开为用户目录。
# shellcheck disable=SC2088
sentry-cli sourcemaps upload \
  --org "${SENTRY_ORG}" \
  --project "${SENTRY_JS_PROJECT}" \
  --release "${SENTRY_RELEASE}" \
  --dist "${SENTRY_DIST}" \
  --url-prefix "~/" \
  "${upload_dir}"

sentry-cli releases --org "${SENTRY_ORG}" finalize "${SENTRY_RELEASE}"
