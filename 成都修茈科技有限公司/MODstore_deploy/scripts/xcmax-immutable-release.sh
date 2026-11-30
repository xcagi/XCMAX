#!/usr/bin/env bash
# Build and atomically promote one exact XCMAX commit on the production host.
# The source checkout is only an object mirror; running services use /opt/xcmax/current.
set -euo pipefail

SOURCE_ROOT="${XCMAX_SOURCE_ROOT:-/root/XCMAX}"
RELEASE_BASE="${XCMAX_RELEASE_BASE:-/opt/xcmax}"
RELEASES_DIR="${RELEASE_BASE%/}/releases"
CURRENT_LINK="${XCMAX_CURRENT_LINK:-${RELEASE_BASE}/current}"
CLI_LAUNCHER_PATH="${XCMAX_CLI_LAUNCHER_PATH:-/usr/local/bin/xcmax-terminal}"
RUNTIME_DIR="${MODSTORE_RUNTIME_DIR:-${RELEASE_BASE}/runtime}"
LIBRARY_DIR="${MODMAN_LIBRARY:-${RUNTIME_DIR%/}/library}"
CATALOG_DIR="${MODSTORE_CATALOG_DIR:-${RUNTIME_DIR%/}/catalog}"
SITE_LINK="${XCMAX_SITE_LINK:-/root/成都修茈科技有限公司}"
PUBLIC_SITE_STATE_DIR="${XCMAX_PUBLIC_SITE_STATE_DIR:-/var/lib/xcmax-public}"
ENV_DIR="${MODSTORE_ENV_DIR:-/etc/xcmax}"
ENV_FILE="${MODSTORE_ENV_FILE:-${ENV_DIR}/modstore.env}"
SCHEDULER_ENV_FILE="${MODSTORE_SCHEDULER_ENV_FILE:-${ENV_DIR}/modstore-scheduler.env}"
TARGET_SHA="${XCMAX_TARGET_SHA:-${1:-}}"
PRODUCT_VERSION="${XCMAX_PRODUCT_VERSION:-1.0.0.1}"
RELEASE_ID="xcagi-${PRODUCT_VERSION}-${TARGET_SHA}"
SIGNED_ARTIFACT_SHA256="${XCMAX_SIGNED_ARTIFACT_SHA256:-}"
GITHUB_REPOSITORY_SLUG="${XCMAX_GITHUB_REPOSITORY:-}"
SITE_SUBDIR="成都修茈科技有限公司"
MODSTORE_SUBDIR="${SITE_SUBDIR}/MODstore_deploy"
LOCK_FILE="${XCMAX_RELEASE_LOCK:-/run/lock/xcmax-immutable-release.lock}"
PUBLICATION_LOCK="${XCMAX_PUBLICATION_LOCK:-/run/lock/xcmax-publication.lock}"
HEALTH_URL="${MODSTORE_DEPLOY_HEALTH_URL:-http://127.0.0.1:9999/api/health}"
SCHEDULER_HEALTH_URL="${MODSTORE_SCHEDULER_HEALTH_URL:-http://127.0.0.1:9990/api/health}"
PUBLIC_HEALTH_URL="${MODSTORE_PUBLIC_HEALTH_URL:-https://xiu-ci.com/api/health}"
RELEASES_TO_KEEP="${XCMAX_RELEASES_TO_KEEP:-4}"

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
POINTER_SYNC="$SCRIPT_DIR/sync_site_download_release.py"
# shellcheck source=immutable_release_runtime.sh
. "$SCRIPT_DIR/immutable_release_runtime.sh"
if [[ "${1:-}" == --rollback-json || "${1:-}" == --submit-rollback-json ]]; then
  export RELEASE_BASE RELEASES_DIR CURRENT_LINK RUNTIME_DIR LIBRARY_DIR CATALOG_DIR \
    SITE_LINK ENV_DIR ENV_FILE SCHEDULER_ENV_FILE SITE_SUBDIR MODSTORE_SUBDIR LOCK_FILE \
    PUBLICATION_LOCK POINTER_SYNC HEALTH_URL SCHEDULER_HEALTH_URL PUBLIC_HEALTH_URL \
    GITHUB_REPOSITORY_SLUG
  if [[ "$1" == --submit-rollback-json ]]; then
    exec python3 "$SCRIPT_DIR/immutable_release_submit.py"
  fi
  exec python3 "$SCRIPT_DIR/immutable_release_recovery.py"
fi





persistent_path() {
  python3 - "$1" "$2" <<'PY'
import sys
from pathlib import Path

path, releases = map(Path, sys.argv[1:])
for member in reversed((path, *path.parents)):
    if member.is_symlink():
        raise SystemExit("persistent state cannot traverse symlinks")
path = path.resolve()
if path.is_relative_to(releases.resolve()):
    raise SystemExit("persistent state must survive release pruning")
print(path)
PY
}

select_library_target() {
  python3 - "$1" "$2" "$3" "$4" <<'PY'
import sys
from pathlib import Path

wanted, active, previous, releases = map(Path, sys.argv[1:])
for member in reversed((active, *active.parents)):
    if member.is_symlink():
        raise SystemExit("active library cannot traverse symlinks")
active, previous, releases = active.resolve(), previous.resolve(), releases.resolve()
if not active.is_relative_to(previous):
    if active.is_relative_to(releases) or "releases" in active.parts:
        raise SystemExit("active library points into another release")
    wanted = active
print(wanted)
PY
}


verify_runtime_mod_compiler() {
  local release_root="$1"
  local node_binary="$2"
  "$node_binary" --input-type=module - "$release_root/FHD/frontend/package.json" <<'JS'
import assert from 'node:assert/strict'
import { readFileSync, realpathSync } from 'node:fs'
import { createRequire } from 'node:module'
import { dirname, relative, resolve, isAbsolute } from 'node:path'

const frontend = dirname(process.argv[2])
const require = createRequire(process.argv[2])
const resolved = realpathSync(require.resolve('esbuild'))
const inside = relative(resolve(frontend, 'node_modules'), resolved)
assert(inside && !inside.startsWith('..') && !isAbsolute(inside), 'esbuild must belong to this release')
const lock = JSON.parse(readFileSync(resolve(frontend, 'package-lock.json'), 'utf8'))
const nativePackage = `@esbuild/${process.platform}-${process.arch}`
const nativePath = realpathSync(require.resolve(`${nativePackage}/bin/esbuild`))
const nativeInside = relative(resolve(frontend, 'node_modules'), nativePath)
assert(nativeInside && !nativeInside.startsWith('..') && !isAbsolute(nativeInside), 'native esbuild must belong to this release')
delete process.env.ESBUILD_BINARY_PATH
const { buildSync, version } = require('esbuild')
assert.equal(version, lock.packages['node_modules/esbuild'].version, 'esbuild must match the frontend lock')
const result = buildSync({
  stdin: { contents: 'export const answer = 21 * 2', loader: 'js' },
  bundle: true, write: false, format: 'esm', platform: 'browser', target: 'es2022',
})
assert.equal(result.outputFiles.length, 1)
const compiled = await import('data:text/javascript;base64,' + Buffer.from(result.outputFiles[0].contents).toString('base64'))
assert.equal(compiled.answer, 42, 'native compiler output must execute correctly')
console.log(JSON.stringify({ runtime_mod_compiler: 'ready', esbuild: version, node: process.version }))
JS
}

[[ "$TARGET_SHA" =~ ^[0-9a-f]{40}$ ]] || fail "XCMAX_TARGET_SHA must be a full 40-character commit SHA"
[[ -z "$SIGNED_ARTIFACT_SHA256" || "$SIGNED_ARTIFACT_SHA256" =~ ^[0-9a-f]{64}$ ]] \
  || fail "XCMAX_SIGNED_ARTIFACT_SHA256 must be a full SHA-256 digest"
case "${XCMAX_PRESERVE_RELEASE_HISTORY:-0}" in 0|1) ;; *) fail "XCMAX_PRESERVE_RELEASE_HISTORY must be 0 or 1" ;; esac
[[ "$PRODUCT_VERSION" =~ ^[0-9]+\.[0-9]+\.[0-9]+(\.[0-9]+)?$ ]] \
  || fail "XCMAX_PRODUCT_VERSION must be a numeric product version"
[[ -d "$SOURCE_ROOT/.git" ]] || fail "source Git mirror not found: $SOURCE_ROOT"
[[ "$RELEASE_BASE" == /opt/xcmax || "${XCMAX_ALLOW_CUSTOM_RELEASE_BASE:-0}" == 1 ]] \
  || fail "custom release base requires XCMAX_ALLOW_CUSTOM_RELEASE_BASE=1"
[[ "$RELEASE_BASE" == /* ]] || fail "XCMAX_RELEASE_BASE must be an absolute path"
[[ "$CLI_LAUNCHER_PATH" == /* ]] || fail "XCMAX_CLI_LAUNCHER_PATH must be an absolute path"
[[ "$RUNTIME_DIR" == /* ]] || fail "MODSTORE_RUNTIME_DIR must be an absolute path"
[[ "$LIBRARY_DIR" == /* ]] || fail "MODMAN_LIBRARY must be an absolute path"
[[ "$RUNTIME_DIR" != "$RELEASES_DIR" && "$RUNTIME_DIR" != "$RELEASES_DIR/"* ]] \
  || fail "MODSTORE_RUNTIME_DIR must survive release pruning"
[[ "$LIBRARY_DIR" != "$RELEASES_DIR" && "$LIBRARY_DIR" != "$RELEASES_DIR/"* ]] \
  || fail "MODMAN_LIBRARY must survive release pruning"
[[ "$CATALOG_DIR" == /* ]] || fail "MODSTORE_CATALOG_DIR must be an absolute path"
[[ "$RELEASES_TO_KEEP" =~ ^[0-9]+$ ]] && (( RELEASES_TO_KEEP >= 2 )) \
  || fail "XCMAX_RELEASES_TO_KEEP must be an integer greater than or equal to 2"
RUNTIME_DIR="$(persistent_path "$RUNTIME_DIR" "$RELEASES_DIR")" || fail "invalid persistent runtime directory"
LIBRARY_DIR="$(persistent_path "$LIBRARY_DIR" "$RELEASES_DIR")" || fail "invalid persistent library directory"
if [[ -n "$GITHUB_REPOSITORY_SLUG" ]] \
  && ! [[ "$GITHUB_REPOSITORY_SLUG" =~ ^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$ ]]; then
  fail "XCMAX_GITHUB_REPOSITORY must be an owner/repository slug when set"
fi

install -d -m 755 "$RELEASES_DIR"
install -d -m 700 "$RUNTIME_DIR"
install -d -m 700 "$ENV_DIR"
install -d -m 755 "$PUBLIC_SITE_STATE_DIR"
exec 9>"$LOCK_FILE"
flock -n 9 || fail "another immutable release is active"

canonical_path() {
  python3 - "$1" <<'PY'
import os
import sys

print(os.path.realpath(sys.argv[1]))
PY
}

release_manifest_matches_directory() {
  local release_root="$1"
  local expected_sha="$2"
  python3 - "$release_root/.xcmax-release.json" "$expected_sha" <<'PY'
import json
import sys

path, expected_sha = sys.argv[1:]
try:
    with open(path, encoding="utf-8") as handle:
        payload = json.load(handle)
except (OSError, ValueError):
    raise SystemExit(1)
raise SystemExit(0 if payload.get("git_sha") == expected_sha else 1)
PY
}

prune_releases() {
  if [[ "${XCMAX_PRESERVE_RELEASE_HISTORY:-0}" == 1 ]]; then
    log "preserving all release history for this invocation"
    return 0
  fi
  local releases_root=""
  local candidate=""
  local candidate_root=""
  local candidate_sha=""
  local protected_root=""
  local is_protected=0
  local kept=0
  local removed=0
  local -a ordered_releases=()
  local -a protected_releases=("$@")
  local recovery_protected=""

  # Read protected service configuration and durable in-flight bindings while
  # holding the same deployment lock used to register independent recovery.
  recovery_protected="$(RELEASES_DIR="$RELEASES_DIR" RUNTIME_DIR="$RUNTIME_DIR" \
    ENV_FILE="$ENV_FILE" SCHEDULER_ENV_FILE="$SCHEDULER_ENV_FILE" \
    python3 "$SCRIPT_DIR/immutable_release_submit.py" --protected-releases)" \
    || fail "cannot verify recovery controller retention"
  while IFS= read -r protected_root; do
    if [[ -n "$protected_root" ]]; then protected_releases+=("$protected_root"); fi
  done <<< "$recovery_protected"

  releases_root="$(canonical_path "$RELEASES_DIR")"
  while IFS= read -r -d '' candidate; do
    ordered_releases+=("$candidate")
  done < <(
    python3 - "$RELEASES_DIR" <<'PY'
import os
import re
import sys

root = sys.argv[1]
items = []
for name in os.listdir(root):
    if not re.fullmatch(r"[0-9a-f]{40}", name):
        continue
    path = os.path.join(root, name)
    if os.path.isdir(path) and not os.path.islink(path):
        items.append((os.stat(path).st_mtime_ns, path))
for _, path in sorted(items, reverse=True):
    sys.stdout.buffer.write(os.fsencode(path) + b"\0")
PY
  )

  # Reserve retention slots for rollback-critical releases before choosing the
  # newest unprotected releases. This keeps the configured limit meaningful
  # even when the current or target release is older than recent candidates.
  for candidate in "${ordered_releases[@]}"; do
    candidate_sha="${candidate##*/}"
    candidate_root="$(canonical_path "$candidate")"
    if [[ "${candidate_root%/*}" != "$releases_root" ]] \
        || [[ ! "$candidate_sha" =~ ^[0-9a-f]{40}$ ]] \
        || [[ -L "$candidate" ]] \
        || ! release_manifest_matches_directory "$candidate_root" "$candidate_sha"; then
      continue
    fi
    for protected_root in "${protected_releases[@]}"; do
      [[ -n "$protected_root" ]] || continue
      if [[ "$candidate_root" == "$(canonical_path "$protected_root")" ]]; then
        (( kept += 1 ))
        break
      fi
    done
  done

  for candidate in "${ordered_releases[@]}"; do
    candidate_sha="${candidate##*/}"
    candidate_root="$(canonical_path "$candidate")"
    if [[ "${candidate_root%/*}" != "$releases_root" ]] \
        || [[ ! "$candidate_sha" =~ ^[0-9a-f]{40}$ ]] \
        || [[ -L "$candidate" ]] \
        || ! release_manifest_matches_directory "$candidate_root" "$candidate_sha"; then
      log "skipping unverified release directory $candidate_sha"
      continue
    fi

    is_protected=0
    for protected_root in "${protected_releases[@]}"; do
      [[ -n "$protected_root" ]] || continue
      if [[ "$candidate_root" == "$(canonical_path "$protected_root")" ]]; then
        is_protected=1
        break
      fi
    done
    if [[ "$is_protected" == 1 ]]; then
      continue
    fi
    if (( kept < RELEASES_TO_KEEP )); then
      (( kept += 1 ))
      continue
    fi

    chmod -R u+w "$candidate_root"
    rm -rf -- "$candidate_root"
    [[ ! -e "$candidate_root" ]] || fail "failed to prune old release $candidate_sha"
    (( removed += 1 ))
    log "pruned old verified release $candidate_sha"
  done
  log "release retention complete kept=$kept removed=$removed limit=$RELEASES_TO_KEEP"
}

CURRENT_ROOT_BEFORE_BUILD=""
if [[ -L "$CURRENT_LINK" ]]; then
  CURRENT_ROOT_BEFORE_BUILD="$(canonical_path "$CURRENT_LINK")"
fi
prune_releases "$CURRENT_ROOT_BEFORE_BUILD" "$RELEASES_DIR/$TARGET_SHA"
if [[ "${XCMAX_RELEASE_PRUNE_ONLY:-0}" == 1 ]]; then
  log "release prune-only maintenance completed"
  exit 0
fi

git -C "$SOURCE_ROOT" fetch --quiet origin main
git -C "$SOURCE_ROOT" cat-file -e "${TARGET_SHA}^{commit}" \
  || fail "target commit is unavailable after fetch: $TARGET_SHA"
REMOTE_MAIN_SHA="$(git -C "$SOURCE_ROOT" rev-parse origin/main)"
verify_fixed_release_approval() {
  [[ -n "${XCMAX_RELEASE_CONTROLLER_SHA:-}" ]] || return 0
  local controller="$XCMAX_RELEASE_CONTROLLER_SHA" approval
  [[ "$controller" =~ ^[0-9a-f]{40}$ ]] || fail "invalid release controller SHA"
  git -C "$SOURCE_ROOT" merge-base --is-ancestor "$controller" origin/main \
    && git -C "$SOURCE_ROOT" merge-base --is-ancestor "$TARGET_SHA" "$controller" \
    || fail "approved release/controller must already belong to main"
  approval="$(git -C "$SOURCE_ROOT" show "$controller:ops/releases/$TARGET_SHA.json")" \
    || fail "committed release approval missing"
  local current health
  health="$(curl --noproxy '*' -fsS --max-time 10 "$HEALTH_URL")" || fail "production health unavailable"
  current="$(RELEASE_APPROVAL="$approval" HEALTH_PAYLOAD="$health" python3 - "$TARGET_SHA" "$PRODUCT_VERSION" "$CURRENT_LINK/.xcmax-release.json" <<'PY_APPROVAL'
import json, os, re, sys
approval = json.loads(os.environ["RELEASE_APPROVAL"])
assert approval["git_sha"] == sys.argv[1] and approval["product_version"] == sys.argv[2]
assert approval["approval_reference"] and approval["approval_scope"]
assert re.fullmatch(r"[0-9a-f]{40}", approval["expected_production_sha"])
with open(sys.argv[3]) as handle:
    current = json.load(handle)["git_sha"]
health = json.loads(os.environ["HEALTH_PAYLOAD"])
assert health.get("ok") is True and health.get("git_sha") == current, "running production identity differs from current release"
assert current in (approval["expected_production_sha"], approval["git_sha"]), "production advanced since approval; refuse overwrite"
print(current)
PY_APPROVAL
)" || fail "production identity differs from approval"
  git -C "$SOURCE_ROOT" merge-base --is-ancestor "$current" "$TARGET_SHA" \
    || fail "approved target would roll production backward"
}
if [[ -n "${XCMAX_RELEASE_CONTROLLER_SHA:-}" ]]; then
  verify_fixed_release_approval
elif [[ "$TARGET_SHA" != "$REMOTE_MAIN_SHA" ]]; then
  fail "non-HEAD release requires committed human approval and verified CI"
fi

migrate_env_file() {
  local destination="$1"
  shift
  [[ -f "$destination" ]] && return 0
  local candidate
  for candidate in "$@"; do
    if [[ -f "$candidate" ]]; then
      install -m 600 "$candidate" "$destination"
      log "migrated protected runtime environment to $destination"
      return 0
    fi
  done
  return 1
}

read_env_value() {
  local source="$1"
  local key="$2"
  python3 - "$source" "$key" <<'PY'
import shlex
import sys

path, expected_key = sys.argv[1:]
for raw in open(path, encoding="utf-8"):
    line = raw.strip()
    if not line or line.startswith("#") or "=" not in line:
        continue
    key, value = line.split("=", 1)
    if key.strip() != expected_key:
        continue
    parsed = shlex.split(value.strip(), comments=False, posix=True)
    print(" ".join(parsed))
    break
PY
}

# The build imports the production app before promotion. Load only the required
# secret from the protected environment so fail-closed startup validation is real
# without sourcing arbitrary EnvironmentFile content into the deployment shell.
migrate_env_file "$ENV_FILE" \
  "$SOURCE_ROOT/$MODSTORE_SUBDIR/.env" \
  "$SITE_LINK/MODstore_deploy/.env" \
  || fail "no production environment file was found"
migrate_env_file "$SCHEDULER_ENV_FILE" \
  "$SOURCE_ROOT/$MODSTORE_SUBDIR/.env.scheduler" \
  "$SITE_LINK/MODstore_deploy/.env.scheduler" \
  || install -m 600 /dev/null "$SCHEDULER_ENV_FILE"
BUILD_JWT_SECRET="$(read_env_value "$ENV_FILE" MODSTORE_JWT_SECRET)"
[[ -n "$BUILD_JWT_SECRET" ]] || fail "protected production env is missing MODSTORE_JWT_SECRET"
[[ ${#BUILD_JWT_SECRET} -ge 32 ]] || fail "protected production MODSTORE_JWT_SECRET is shorter than 32 characters"
BUILD_DATABASE_URL="$(read_env_value "$ENV_FILE" MODSTORE_DATABASE_URL)"
if [[ -z "$BUILD_DATABASE_URL" ]]; then
  BUILD_DATABASE_URL="$(read_env_value "$ENV_FILE" DATABASE_URL)"
fi
[[ -n "$BUILD_DATABASE_URL" ]] || fail "protected production env is missing MODSTORE_DATABASE_URL or DATABASE_URL"
BUILD_AUTO_PUBLISH_TOKEN="$(read_env_value "$ENV_FILE" MODSTORE_AUTO_PUBLISH_TOKEN)"
[[ -n "$BUILD_AUTO_PUBLISH_TOKEN" ]] || fail "protected production env is missing MODSTORE_AUTO_PUBLISH_TOKEN"
[[ ${#BUILD_AUTO_PUBLISH_TOKEN} -ge 32 ]] || fail "protected production MODSTORE_AUTO_PUBLISH_TOKEN is shorter than 32 characters"
unset BUILD_AUTO_PUBLISH_TOKEN

PAYMENT_SERVICE_PRESENT=0
PAYMENT_JAVA_BIN=/usr/bin/java
if systemctl cat modstore-payment.service >/dev/null 2>&1; then
  PAYMENT_SERVICE_PRESENT=1
  resolve_java_home
  PAYMENT_JAVA_BIN="${JAVA_HOME}/bin/java"
fi

RUNTIME_NODE_BIN="$(command -v node)" || fail "Node.js is required by the private Mod compiler"
RUNTIME_NODE_BIN="$(readlink -f "$RUNTIME_NODE_BIN")"
[[ "$RUNTIME_NODE_BIN" == /* && -x "$RUNTIME_NODE_BIN" ]] \
  || fail "private Mod compiler requires an executable absolute Node.js path"

FINAL_ROOT="${RELEASES_DIR}/${TARGET_SHA}"
if [[ -f "$FINAL_ROOT/.xcmax-release.json" ]]; then
  EXISTING_SHA="$(python3 -c 'import json,sys; print(json.load(open(sys.argv[1]))["git_sha"])' "$FINAL_ROOT/.xcmax-release.json")"
  [[ "$EXISTING_SHA" == "$TARGET_SHA" ]] || fail "existing release identity mismatch"
  log "reusing prepared release $TARGET_SHA"
else
  BUILD_ROOT="$(mktemp -d "${RELEASES_DIR}/.${TARGET_SHA}.build.XXXXXX")"
  SOURCE_ARCHIVE="$(mktemp "${RELEASES_DIR}/.${TARGET_SHA}.source.XXXXXX.tar")"
  cleanup_build() { rm -rf -- "$BUILD_ROOT"; rm -f -- "$SOURCE_ARCHIVE"; }
  trap cleanup_build EXIT
  log "extracting exact Git archive $TARGET_SHA"
  git -C "$SOURCE_ROOT" -c tar.umask=0002 archive --format=tar "$TARGET_SHA" > "$SOURCE_ARCHIVE"
  [[ "$(git get-tar-commit-id < "$SOURCE_ARCHIVE")" == "$TARGET_SHA" ]] \
    || fail "release archive does not identify the exact Git commit"
  ARTIFACT_SHA="$(sha256sum "$SOURCE_ARCHIVE" | awk '{print $1}')"
  [[ -z "$SIGNED_ARTIFACT_SHA256" || "$ARTIFACT_SHA" == "$SIGNED_ARTIFACT_SHA256" ]] \
    || fail "release archive differs from the signed artifact"
  tar -xf "$SOURCE_ARCHIVE" -C "$BUILD_ROOT"
  rm -f -- "$SOURCE_ARCHIVE"
  DEPLOY_DIR="$BUILD_ROOT/$MODSTORE_SUBDIR"
  [[ -f "$DEPLOY_DIR/pyproject.toml" ]] || fail "MODstore pyproject missing from release"

  log "creating release-specific Python environment"
  python3 -m venv "$DEPLOY_DIR/.venv"
  "$DEPLOY_DIR/.venv/bin/python" -m pip install -q --upgrade pip
  (cd "$DEPLOY_DIR" && .venv/bin/pip install -q \
    "$BUILD_ROOT/FHD/packages/retort_dispatch_contracts" \
    "$BUILD_ROOT/packages/retort_engine" "$BUILD_ROOT/packages/xcagi_common" \
    "$BUILD_ROOT/FHD/packages/xcagi_langgraph_core" \
    "$BUILD_ROOT/FHD/packages/xcagi_langgraph_checkpoint" \
    "$BUILD_ROOT/FHD/packages/xcagi_langgraph_checkpoint_backends/checkpoint-sqlite" \
    "$BUILD_ROOT/FHD/packages/xcagi_langgraph_checkpoint_backends/checkpoint-postgres" \
    "$BUILD_ROOT/FHD/packages/xcagi_langgraph_prebuilt" "$BUILD_ROOT/FHD/packages/xcagi_langgraph_sdk" \
    -e '.[web,knowledge,evolution-metrics,governance,llm-router]')
  "$DEPLOY_DIR/.venv/bin/python" -c \
    'import langgraph.checkpoint.postgres; import retort_dispatch_contracts; from modstore_server.integrations.repository_packages import load_repository_module; load_repository_module("retort_engine.intent_alignment"); load_repository_module("retort_engine.clarification"); load_repository_module("retort_engine.evolution_workflow"); load_repository_module("retort_engine.evolution_optimizer"); load_repository_module("xcagi_common.employee_pack")'
  mkdir -p "$BUILD_ROOT/.runtime-build"
  MODSTORE_ENV=production \
    MODSTORE_JWT_SECRET="$BUILD_JWT_SECRET" \
    MODSTORE_RUNTIME_DIR="$BUILD_ROOT/.runtime-build" \
    LITELLM_LOCAL_MODEL_COST_MAP=True \
    "$DEPLOY_DIR/.venv/bin/python" -c 'import fastapi, litellm, pytest, pytest_cov, uvicorn, modstore_server.app'
  rm -rf -- "$BUILD_ROOT/.runtime-build"

  log "installing the locked private Mod compiler inside the release"
  command -v npm >/dev/null 2>&1 || fail "npm is required by the private Mod compiler"
  (
    export PATH="$(dirname "$RUNTIME_NODE_BIN"):$PATH"
    npm ci --prefix "$BUILD_ROOT/FHD/frontend" --include=dev --include=optional \
      --ignore-scripts --no-audit --no-fund
  )
  # The real native esbuild binary must work without lifecycle downloads.
  verify_runtime_mod_compiler "$BUILD_ROOT" "$RUNTIME_NODE_BIN" \
    || fail "private Mod compiler is unavailable in the prepared release"

  if [[ -f "$DEPLOY_DIR/market/package-lock.json" ]]; then
    command -v npm >/dev/null 2>&1 || fail "npm is required to build the market"
    log "building market assets inside the release"
    # The browser bundle uses onnxruntime-web.  @huggingface/transformers also
    # declares onnxruntime-node, whose install hook downloads a native release
    # index and fails behind the production network's redirecting proxy.  Keep
    # the immutable build deterministic by skipping dependency lifecycle hooks,
    # then install only the native bindings required by Vite/Rollup/esbuild.
    (
      cd "$DEPLOY_DIR/market"
      npm ci --no-audit --legacy-peer-deps --ignore-scripts
      node scripts/install-native-bindings.mjs
      VITE_PUBLIC_BASE=/market/ npm run build
    )
    [[ -f "$DEPLOY_DIR/market/dist/index.html" ]] || fail "market build produced no index.html"
  fi

  "$RUNTIME_NODE_BIN" "$BUILD_ROOT/scripts/dev/materialize_media_assets.mjs" marketing \
    || fail "cannot reconstruct checksum-pinned public site media"

  if [[ "$PAYMENT_SERVICE_PRESENT" == 1 ]]; then
    command -v mvn >/dev/null 2>&1 || fail "mvn is required by the active payment service"
    log "packaging the CI-tested Java payment service"
    (cd "$DEPLOY_DIR/java_payment_service" && mvn -B -q -DskipTests package)
    [[ -f "$DEPLOY_DIR/java_payment_service/target/payment-service-1.0.0.jar" ]] \
      || fail "payment service jar missing after build"
  fi

  python3 "$POINTER_SYNC" --site-root "$(dirname "$DEPLOY_DIR")" \
    --published-site-root "$SITE_LINK" \
    --published-hotfix "/var/www/update/releases/stable/enterprise/download-windows-hotfix.json" \
    || fail "cannot preserve existing public desktop pointers"

  TREE_SHA="$(git -C "$SOURCE_ROOT" rev-parse "${TARGET_SHA}^{tree}")"
  SUNBIRD_TREE_SHA="$(git -C "$SOURCE_ROOT" rev-parse "${TARGET_SHA}:FHD/mods/industry/sunbird-attendance-custom")"
  python3 - "$BUILD_ROOT/.xcmax-release.json" "$TARGET_SHA" "$TREE_SHA" "$ARTIFACT_SHA" "$PRODUCT_VERSION" "$RELEASE_ID" "$SUNBIRD_TREE_SHA" "$SOURCE_ROOT" <<'PY'
import datetime
import hashlib
import json
import runpy
import subprocess
import sys
from pathlib import Path

path, git_sha, tree_sha, artifact_sha, product_version, release_id, sunbird_tree, source_root = sys.argv[1:]
root = Path(path).parent
source_path = "FHD/mods/industry/sunbird-attendance-custom"
source_files, source_hash = runpy.run_path(str(root / "成都修茈科技有限公司/MODstore_deploy/modstore_server/customer_delivery_versioned.py"))["source_fingerprints"](root / source_path)
tree_rows = subprocess.run(
    ["git", "-C", source_root, "ls-tree", "-r", "-z", git_sha, "--", source_path],
    check=True, capture_output=True,
).stdout
git_files = {}
for row in tree_rows.split(b"\0"):
    if not row:
        continue
    metadata, path_bytes = row.split(b"\t", 1)
    mode, kind, object_id = metadata.decode("ascii").split()
    if mode not in {"100644", "100755"} or kind != "blob":
        raise SystemExit("Sunbird main tree contains a non-file entry")
    rel = path_bytes.decode("utf-8").removeprefix(source_path + "/")
    blob = subprocess.run(
        ["git", "-C", source_root, "cat-file", "blob", object_id],
        check=True, capture_output=True,
    ).stdout
    git_files[rel] = hashlib.sha256(blob).hexdigest()
if not git_files or git_files != source_files:
    raise SystemExit("Sunbird release source differs from the pinned main Git tree")
payload = {
    "artifact_sha256": artifact_sha,
    "built_at": datetime.datetime.now(datetime.timezone.utc).isoformat(),
    "git_sha": git_sha,
    "git_tree": tree_sha,
    "product_version": product_version,
    "release_id": release_id,
    "private_mod_sources": {
        "sunbird-attendance-custom": {
            "git_tree": sunbird_tree,
            "sha256": source_hash,
            "files": source_files,
        }
    },
}
with open(path, "w", encoding="utf-8") as handle:
    json.dump(payload, handle, indent=2, sort_keys=True)
    handle.write("\n")
PY
  chmod -R a-w "$BUILD_ROOT"
  mv "$BUILD_ROOT" "$FINAL_ROOT"
  trap - EXIT
fi
unset BUILD_JWT_SECRET
verify_public_pointers "$FINAL_ROOT" || fail "prepared release has stale desktop pointers; reconcile before migration"

chmod 0555 "$FINAL_ROOT"

DEPLOY_DIR="$FINAL_ROOT/$MODSTORE_SUBDIR"
verify_runtime_mod_compiler "$FINAL_ROOT" "$RUNTIME_NODE_BIN" \
  || fail "private Mod compiler verification failed before promotion"
EXPECTED_ARTIFACT_SHA="$(python3 -c 'import json,sys; print(json.load(open(sys.argv[1]))["artifact_sha256"])' "$FINAL_ROOT/.xcmax-release.json")"
[[ "$EXPECTED_ARTIFACT_SHA" =~ ^[0-9a-f]{64}$ ]] || fail "release artifact SHA256 is invalid"
[[ -z "$SIGNED_ARTIFACT_SHA256" || "$EXPECTED_ARTIFACT_SHA" == "$SIGNED_ARTIFACT_SHA256" ]] \
  || fail "prepared release differs from the signed artifact"
python3 - "$FINAL_ROOT/.xcmax-release.json" "$PRODUCT_VERSION" "$RELEASE_ID" <<'PY'
import json
import sys

with open(sys.argv[1], encoding="utf-8") as handle:
    manifest = json.load(handle)
if (manifest.get("product_version"), manifest.get("release_id")) != tuple(sys.argv[2:]):
    raise SystemExit("prepared release version or release id differs from the approval")
PY

# Migrate schema before symlink switch; failure leaves currently served release untouched.
verify_fixed_release_approval
log "applying database migrations for $TARGET_SHA"
(
  cd "$DEPLOY_DIR"
  MODSTORE_DATABASE_URL="$BUILD_DATABASE_URL" .venv/bin/python scripts/upgrade_database.py
)
unset BUILD_DATABASE_URL

# Move the legacy inline SECRET_KEY into the protected environment without logging it.
LEGACY_SECRET_DROPIN="/etc/systemd/system/modstore.service.d/zz-secret-key.conf"
if [[ -f "$LEGACY_SECRET_DROPIN" ]]; then
  python3 - "$LEGACY_SECRET_DROPIN" "$ENV_FILE" <<'PY'
import os
import shlex
import sys

source, destination = sys.argv[1:]
values = {}
for raw in open(source, encoding="utf-8"):
    raw = raw.strip()
    if not raw.startswith("Environment="):
        continue
    for token in shlex.split(raw.removeprefix("Environment=")):
        if "=" in token:
            key, value = token.split("=", 1)
            if key == "SECRET_KEY":
                values[key] = value
if values:
    lines = open(destination, encoding="utf-8").read().splitlines()
    lines = [line for line in lines if not line.startswith("SECRET_KEY=")]
    lines.append("SECRET_KEY=" + values["SECRET_KEY"])
    temporary = destination + ".tmp"
    with open(temporary, "w", encoding="utf-8") as handle:
        handle.write("\n".join(lines) + "\n")
    os.chmod(temporary, 0o600)
    os.replace(temporary, destination)
PY
  install -m 600 "$LEGACY_SECRET_DROPIN" "${ENV_DIR}/legacy-zz-secret-key.conf.backup"
  rm -f -- "$LEGACY_SECRET_DROPIN"
  log "migrated legacy inline service secret into protected env"
fi

if [[ ! -L "$CURRENT_LINK" ]]; then
  [[ ! -e "$CURRENT_LINK" ]] || fail "$CURRENT_LINK exists and is not a symlink"
  ln -s "$SOURCE_ROOT" "$CURRENT_LINK"
fi
PREVIOUS_ROOT="$(readlink -f "$CURRENT_LINK")"
[[ -d "$PREVIOUS_ROOT" ]] || fail "current release target is invalid: $PREVIOUS_ROOT"

# Published package bytes and the catalog index must survive release pruning.
case "$(canonical_path "$CATALOG_DIR")" in
  "$(canonical_path "$RELEASES_DIR")"/*) fail "catalog directory cannot live inside immutable releases" ;;
esac
# Public runtime projections must survive immutable release promotion.  Seed
# the persistent nginx root once from the previous release when available;
# subsequent authenticated founder snapshots update this same external file.
PUBLIC_PROJECTION_PATH="${PUBLIC_SITE_STATE_DIR}/download-founder-autonomy.json"
if [[ ! -f "$PUBLIC_PROJECTION_PATH" ]]; then
  for candidate in \
    "${PREVIOUS_ROOT}/${SITE_SUBDIR}/download-founder-autonomy.json" \
    "${PREVIOUS_ROOT}/${MODSTORE_SUBDIR}/market/public/download-founder-autonomy.json"; do
    if [[ -f "$candidate" ]]; then
      install -m 644 "$candidate" "$PUBLIC_PROJECTION_PATH"
      log "seeded persistent public founder projection"
      break
    fi
  done
fi

if [[ -e "$SITE_LINK" && ! -L "$SITE_LINK" ]]; then
  fail "$SITE_LINK must be a symlink for atomic public-site promotion"
fi


verify_catalog_runtime_dir() {
  local pid=""
  pid="$(systemctl show "$1" -p MainPID --value)"
  [[ "$pid" =~ ^[1-9][0-9]*$ ]] || return 1
  python3 - "/proc/$pid/environ" "$CATALOG_DIR" <<'PY'
import sys

with open(sys.argv[1], "rb") as handle:
    entries = handle.read().split(b"\0")
assert ("MODSTORE_CATALOG_DIR=" + sys.argv[2]).encode() in entries
PY
}

install_cli_launcher() {
  local launcher_dir=""
  local launcher_tmp=""
  launcher_dir="$(dirname "$CLI_LAUNCHER_PATH")"
  launcher_tmp="${CLI_LAUNCHER_PATH}.tmp.$$"
  install -d -m 755 "$launcher_dir"
  cat > "$launcher_tmp" <<EOF
#!/usr/bin/env bash
set -euo pipefail
exec "${CURRENT_LINK}/${MODSTORE_SUBDIR}/.venv/bin/python" \
  "${CURRENT_LINK}/${MODSTORE_SUBDIR}/scripts/xcmax_terminal.py" "\$@"
EOF
  chmod 755 "$launcher_tmp"
  mv -f "$launcher_tmp" "$CLI_LAUNCHER_PATH"
}

verify_cli_identity() {
  local cli_payload=""
  cli_payload="$("$CLI_LAUNCHER_PATH" version --json)" || return 1
  CLI_PAYLOAD="$cli_payload" python3 - "$TARGET_SHA" "$EXPECTED_ARTIFACT_SHA" <<'PY'
import json
import os
import sys

expected_sha, expected_artifact = sys.argv[1:]
payload = json.loads(os.environ["CLI_PAYLOAD"])
metrics = payload.get("metrics") or {}
assert payload.get("ok") is True
assert payload.get("read_only") is True
assert metrics.get("git_sha") == expected_sha
assert metrics.get("artifact_sha256") == expected_artifact
PY
}



verify_customer_value_reconciler() {
  local payload
  payload="$(curl --noproxy '*' -fsS --max-time 10 "${SCHEDULER_HEALTH_URL%/api/health}/api/scheduler/runtime?stale_after_seconds=900")" || return 1
  SCHEDULER_RUNTIME_PAYLOAD="$payload" python3 - <<'PY'
import json
import os

payload = json.loads(os.environ["SCHEDULER_RUNTIME_PAYLOAD"])
# This deployment gate owns one authoritative job.  The runtime endpoint's
# global ok/status is intentionally allowed to be degraded by unrelated jobs;
# coupling promotion to it would turn a truthful scheduler warning into a
# release-wide outage even when customer-value reconciliation succeeded.
assert isinstance(payload.get("jobs"), list)
jobs = {
    str(item.get("job_id")): item
    for item in payload.get("jobs") or []
    if isinstance(item, dict)
}
job = jobs.get("customer_value_reconciler") or {}
assert job.get("state") == "healthy"
assert job.get("last_status") == "success"
assert int(job.get("consecutive_failures") or 0) == 0
PY
}

PREVIOUS_SHA=""
PREVIOUS_ARTIFACT_SHA=""
PREVIOUS_VERSION="$PRODUCT_VERSION"
PREVIOUS_RELEASE_ID=""
if [[ -f "$PREVIOUS_ROOT/.xcmax-release.json" ]]; then
  PREVIOUS_SHA="$(python3 -c 'import json,sys; print(json.load(open(sys.argv[1])).get("git_sha", ""))' "$PREVIOUS_ROOT/.xcmax-release.json")"
  PREVIOUS_ARTIFACT_SHA="$(python3 -c 'import json,sys; print(json.load(open(sys.argv[1])).get("artifact_sha256", ""))' "$PREVIOUS_ROOT/.xcmax-release.json")"
  PREVIOUS_VERSION="$(python3 -c 'import json,sys; print(json.load(open(sys.argv[1])).get("product_version") or sys.argv[2])' "$PREVIOUS_ROOT/.xcmax-release.json" "$PRODUCT_VERSION")"
  PREVIOUS_RELEASE_ID="$(python3 -c 'import json,sys; print(json.load(open(sys.argv[1])).get("release_id", ""))' "$PREVIOUS_ROOT/.xcmax-release.json")"
elif [[ -d "$PREVIOUS_ROOT/.git" ]]; then
  PREVIOUS_SHA="$(git -C "$PREVIOUS_ROOT" rev-parse HEAD 2>/dev/null || true)"
fi
PREVIOUS_RELEASE_ID="${PREVIOUS_RELEASE_ID:-xcagi-${PREVIOUS_VERSION}-${PREVIOUS_SHA}}"
[[ -z "$PREVIOUS_SHA" || "$PREVIOUS_SHA" =~ ^[0-9a-f]{40}$ ]] || fail "previous runtime Git SHA is invalid"
PREVIOUS_LIBRARY_DIR="$(python3 - "${PREVIOUS_ROOT}/${MODSTORE_SUBDIR}" "$(systemctl show modstore.service -p MainPID --value)" <<'PY'
import json
import os
import sys
from pathlib import Path

deploy, pid = sys.argv[1:]
value = ""
if pid.isdigit() and int(pid) > 0:
    try:
        entries = Path(f"/proc/{pid}/environ").read_bytes().split(b"\0")
        value = next((e.partition(b"=")[2].decode() for e in entries if e.startswith(b"MODMAN_LIBRARY=")), "")
    except OSError:
        pass
config = Path(deploy) / ".modstore-config.json"
if config.is_symlink():
    raise SystemExit("previous library configuration cannot be a symlink")
if config.is_file():
    value = json.loads(config.read_text()).get("library_root") or value
print(Path(value or str(Path(deploy) / "library")).expanduser().absolute())
PY
)"
LIBRARY_DIR="$(select_library_target "$LIBRARY_DIR" "$PREVIOUS_LIBRARY_DIR" "$PREVIOUS_ROOT" "$RELEASES_DIR")" \
  || fail "active library directory requires explicit reconciliation"
LIBRARY_DIR="$(persistent_path "$LIBRARY_DIR" "$RELEASES_DIR")" || fail "invalid persistent library directory"


CATALOG_SOURCE="${PREVIOUS_ROOT}/${MODSTORE_SUBDIR}/modstore_server/catalog_data"
ACTIVE_CATALOG_DIR="$(python3 - "$(systemctl show modstore.service -p MainPID --value)" "$CATALOG_SOURCE" "${ENV_DIR}/modstore-release.env" "$PREVIOUS_SHA" <<'PY'
import os
import sys

pid, fallback, release_env, previous_sha = sys.argv[1:]
value = ""
if pid.isdigit() and int(pid) > 0:
    try:
        with open(f"/proc/{pid}/environ", "rb") as handle:
            entries = handle.read().split(b"\0")
        value = next((e.partition(b"=")[2].decode() for e in entries if e.startswith(b"MODSTORE_CATALOG_DIR=")), "")
    except OSError:
        pass
if not value and previous_sha:
    try:
        with open(release_env, encoding="utf-8") as handle:
            values = dict(line.rstrip("\n").split("=", 1) for line in handle if "=" in line)
        if values.get("MODSTORE_GIT_SHA") == previous_sha:
            value = values.get("MODSTORE_CATALOG_DIR", "")
    except OSError:
        pass
print(os.path.realpath(value or fallback))
PY
)"
[[ "$ACTIVE_CATALOG_DIR" == "$(canonical_path "$CATALOG_DIR")" || "$ACTIVE_CATALOG_DIR" == "$(canonical_path "$CATALOG_SOURCE")" ]] \
  || fail "active catalog uses a different external directory: $ACTIVE_CATALOG_DIR"
CATALOG_SERVICES_STOPPED=0
RELEASE_SWITCHED=0
CATALOG_STAGE=""
recover_catalog_migration() {
  local status=$?
  if [[ -n "$CATALOG_STAGE" && -d "$CATALOG_STAGE" ]]; then
    rm -rf -- "$CATALOG_STAGE" || log "could not remove incomplete catalog stage: $CATALOG_STAGE"
    CATALOG_STAGE=""
  fi
  if [[ "$status" != 0 && "$CATALOG_SERVICES_STOPPED" == 1 ]]; then
    if [[ "$RELEASE_SWITCHED" == 1 ]]; then rollback || true
    else systemctl start modstore.service modstore-scheduler.service || true
    fi
  fi
}
trap recover_catalog_migration EXIT
migrate_delivery_state() {
  PYTHONPATH="$DEPLOY_DIR" "$DEPLOY_DIR/.venv/bin/python" - \
    "${PREVIOUS_ROOT}/${MODSTORE_SUBDIR}" "$RUNTIME_DIR" "$LIBRARY_DIR" "$PREVIOUS_LIBRARY_DIR" "$1" "$ENV_FILE" "$DEPLOY_DIR" "$SOURCE_ROOT" "$RELEASES_DIR" <<'PY'
import json
import sys
from pathlib import Path

from dotenv import load_dotenv
from modstore_server.customer_delivery_sources import migrate_private_delivery_state

previous, runtime, library, previous_library, mode, environment, candidate, source_root, releases = sys.argv[1:]
load_dotenv(environment, override=False)
config = Path(candidate) / ".modstore-config.json"
if config.is_symlink():
    raise SystemExit("candidate library configuration cannot be a symlink")
if config.is_file():
    configured = json.loads(config.read_text()).get("library_root")
    if configured and Path(configured).expanduser().absolute() != Path(library):
        raise SystemExit("candidate library_root conflicts with persistent MODMAN_LIBRARY")
try:
    result = migrate_private_delivery_state(
        Path(previous), Path(runtime), library=Path(library),
        legacy_library=Path(previous_library), dry_run=mode == "true",
        bootstrap_source=Path(source_root), releases_root=Path(releases),
    )
except (OSError, ValueError) as error:
    print(json.dumps({"ok": False, "error": str(error)}, ensure_ascii=False))
    raise SystemExit(1) from error
print(json.dumps(result, ensure_ascii=False))
PY
}
migrate_delivery_state true
verify_fixed_release_approval  # live :9999 health; must precede stop
CATALOG_SERVICES_STOPPED=1
systemctl stop modstore.service modstore-scheduler.service
if [[ "$ACTIVE_CATALOG_DIR" != "$(canonical_path "$CATALOG_DIR")" ]]; then
  CATALOG_SERVICES_STOPPED=1
  systemctl stop modstore.service modstore-scheduler.service
  [[ -f "$CATALOG_SOURCE/packages.json" ]] || fail "active catalog index is missing"
  install -d -m 700 "$(dirname "$CATALOG_DIR")"
  CATALOG_STAGE="$(mktemp -d "$(dirname "$CATALOG_DIR")/.catalog.XXXXXX")"
  cp -a "$CATALOG_SOURCE/." "$CATALOG_STAGE/"
  install -d -m 700 "$CATALOG_STAGE/files"
  python3 - "${PREVIOUS_ROOT}/${MODSTORE_SUBDIR}/modstore_server/market_files" "$CATALOG_STAGE/market_files" <<'PY'
import shutil
import sys
from pathlib import Path

source, target = map(Path, sys.argv[1:])
if source.is_dir():
    target.mkdir(parents=True, exist_ok=True)
    for item in source.iterdir():
        if not item.is_file() or item.is_symlink():
            continue
        shutil.copy2(item, target / item.name)
PY
  chmod -R u+rwX "$CATALOG_STAGE"
  if [[ -e "$CATALOG_DIR" ]]; then
    diff -qr "$CATALOG_STAGE" "$CATALOG_DIR" >/dev/null \
      || fail "inactive catalog differs from live snapshot; reconcile before promotion"
    rm -rf -- "$CATALOG_STAGE"
  else
    mv "$CATALOG_STAGE" "$CATALOG_DIR"
  fi
  CATALOG_STAGE=""
fi
python3 - "$CATALOG_DIR/packages.json" <<'PY' || fail "persistent catalog index is invalid"
import json
import sys

with open(sys.argv[1], encoding="utf-8") as handle:
    payload = json.load(handle)
assert isinstance(payload, dict) and isinstance(payload.get("packages"), list)
PY
migrate_delivery_state false

# Acquire only after the build/migrations. Keep this lock through health checks
# and rollback; those paths must not reacquire it through a child publisher.
acquire_publication_lock
verify_public_pointers "$FINAL_ROOT" || fail "public desktop pointers changed before activation"
clear_corp_download_marker "$FINAL_ROOT" || fail "unsafe deployment marker path before activation"
ln -s "$FINAL_ROOT" "${CURRENT_LINK}.next"
mv -Tf "${CURRENT_LINK}.next" "$CURRENT_LINK"
RELEASE_SWITCHED=1
ln -s "${CURRENT_LINK}/${SITE_SUBDIR}" "${SITE_LINK}.next"
mv -Tf "${SITE_LINK}.next" "$SITE_LINK"
install_cli_launcher
write_service_units
systemctl daemon-reload
systemctl enable modstore.service modstore-scheduler.service >/dev/null

if [[ "$PAYMENT_SERVICE_PRESENT" == 1 ]]; then
  if ! systemctl restart modstore-payment.service; then
    rollback
    fail "payment service failed to restart"
  fi
  PAYMENT_READY=0
  for _ in $(seq 1 60); do
    if systemctl is-active --quiet modstore-payment.service \
        && curl --noproxy '*' -fsS --max-time 5 http://127.0.0.1:8080/actuator/health >/dev/null \
        && verify_payment_identity "$TARGET_SHA" "$EXPECTED_ARTIFACT_SHA"; then
      PAYMENT_READY=1
      break
    fi
    sleep 2
  done
  if [[ "$PAYMENT_READY" != 1 ]]; then
    rollback
    fail "payment exact-SHA identity verification failed"
  fi
fi

if ! systemctl restart modstore.service modstore-scheduler.service; then
  rollback
  fail "MODstore services failed to restart"
fi

READY=0
for _ in $(seq 1 60); do
  if systemctl is-active --quiet modstore.service modstore-scheduler.service \
      && verify_health_identity "$HEALTH_URL" "$TARGET_SHA" "$EXPECTED_ARTIFACT_SHA" \
      && verify_health_identity "$SCHEDULER_HEALTH_URL" "$TARGET_SHA" "$EXPECTED_ARTIFACT_SHA" \
      && verify_catalog_runtime_dir modstore.service \
      && verify_catalog_runtime_dir modstore-scheduler.service; then
    READY=1
    break
  fi
  sleep 2
done
if [[ "$READY" != 1 ]]; then
  rollback
  fail "exact-SHA local health verification failed"
fi

RECONCILER_READY=0
for _ in $(seq 1 30); do
  if verify_customer_value_reconciler; then
    RECONCILER_READY=1
    break
  fi
  sleep 2
done
if [[ "$RECONCILER_READY" != 1 ]]; then
  rollback
  fail "customer value reconciler did not prove a successful authoritative run"
fi

if ! verify_cli_identity; then
  rollback
  fail "xcmax-terminal exact-SHA identity verification failed"
fi

if [[ -n "$PUBLIC_HEALTH_URL" ]] \
    && ! verify_health_identity "$PUBLIC_HEALTH_URL" "$TARGET_SHA" "$EXPECTED_ARTIFACT_SHA"; then
  rollback
  fail "exact-SHA public health verification failed"
fi
log "release promoted and verified git_sha=$TARGET_SHA root=$FINAL_ROOT"
CATALOG_SERVICES_STOPPED=0
trap - EXIT
prune_releases "$FINAL_ROOT" "$PREVIOUS_ROOT" "$(canonical_path "$CURRENT_LINK")"
