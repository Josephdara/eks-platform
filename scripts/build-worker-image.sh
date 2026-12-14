#!/usr/bin/env bash
# Builds the worker image with a fresh ClamAV signature database, checks it
# locally, and pushes it to ECR after you approve.
#
# Usage: scripts/build-worker-image.sh   (AWS_PROFILE defaults to saa-lab-tf)
set -euo pipefail

REPO_ROOT=$(cd "$(dirname "$0")/.." && pwd)
cd "$REPO_ROOT"

export AWS_PROFILE="${AWS_PROFILE:-saa-lab-tf}"
REGION=us-east-1
PLATFORM=linux/amd64
CLAMAV_BASE_TAG=clamav/clamav-debian:1.5_base
MAX_DB_AGE_SECONDS=$((48 * 3600))
SIZE_LIMIT_BYTES=$((50 * 1024 * 1024))
SIGNATURES_IMAGE=eks-platform-worker-signatures:local
LOCAL_IMAGE=eks-platform-worker:local
SMOKE_CONTAINER=eks-platform-worker-smoke
EICAR='X5O!P%@AP[4\PZX54(P^)7CC)7}$EICAR-STANDARD-ANTIVIRUS-TEST-FILE!$H+H*'

log() { printf '%s  %s\n' "$(date -u +%H:%M:%S)" "$*"; }
fail() { printf 'ERROR: %s\n' "$*" >&2; exit 1; }
iso_time() { date -u -r "$1" +%Y-%m-%dT%H:%M:%SZ 2>/dev/null || date -u -d "@$1" +%Y-%m-%dT%H:%M:%SZ; }

# 1. Preflight: the revision label must describe exactly what is built.
docker info >/dev/null 2>&1 || fail "Docker is not running"
GIT_REVISION=$(git rev-parse HEAD)
REMOTE_REVISION=$(git ls-remote origin refs/heads/main 2>/dev/null | cut -f1)
[ "$GIT_REVISION" = "$REMOTE_REVISION" ] ||
  fail "local HEAD ${GIT_REVISION:0:7} differs from origin/main ${REMOTE_REVISION:0:7}"
[ -z "$(git status --porcelain -- app/worker)" ] || fail "app/worker has uncommitted changes"

BASE_DIGEST=$(docker buildx imagetools inspect "$CLAMAV_BASE_TAG" | awk '/^Digest:/ && !d {d = $2} END {print d}')
[[ "$BASE_DIGEST" == sha256:* ]] || fail "could not resolve the digest of $CLAMAV_BASE_TAG"
CLAMAV_BASE="${CLAMAV_BASE_TAG}@${BASE_DIGEST}"
log "Base: $CLAMAV_BASE"

BUILD_ARGS=(--platform "$PLATFORM"
  --build-arg "CLAMAV_BASE=$CLAMAV_BASE"
  --build-arg "SIGNATURES_FETCH_ID=$(date -u +%Y%m%dT%H%M%SZ)")

# 2. Download the signatures and read their versions from the CVD headers.
log "Downloading signatures with freshclam"
docker buildx build "${BUILD_ARGS[@]}" --target signatures --load -t "$SIGNATURES_IMAGE" app/worker

read_headers() {
  docker run --rm --platform "$PLATFORM" --entrypoint sh "$1" -c '
    for db in daily main bytecode; do
      f=$(ls /var/lib/clamav/$db.cvd /var/lib/clamav/$db.cld 2>/dev/null | head -n 1)
      [ -n "$f" ] || { echo "missing $db database" >&2; exit 1; }
      printf "%s:%s\n" "$db" "$(head -c 512 "$f" | tr -d "\000")"
    done'
}

# CVD header: ClamAV-VDB:<time>:<version>:<signatures>:<level>:<md5>:<dsig>:<builder>:<epoch>
header_field() { awk -F: -v db="$1" -v n="$2" '$1 == db {gsub(/ /, "", $(n + 1)); print $(n + 1)}' <<<"$HEADERS"; }

HEADERS=$(read_headers "$SIGNATURES_IMAGE")
DB_DAILY_VERSION=$(header_field daily 3)
DB_DAILY_EPOCH=$(header_field daily 9)
DB_MAIN_VERSION=$(header_field main 3)
DB_BYTECODE_VERSION=$(header_field bytecode 3)
for v in "$DB_DAILY_VERSION" "$DB_MAIN_VERSION" "$DB_BYTECODE_VERSION"; do
  [[ "$v" =~ ^[0-9]+$ ]] || fail "could not read a database version from the CVD headers"
done
[[ "$DB_DAILY_EPOCH" =~ ^[0-9]{10}$ ]] || fail "could not read the daily database build time"

SIGTOOL_VERSION=$(docker run --rm --platform "$PLATFORM" --entrypoint sh "$SIGNATURES_IMAGE" -c \
  'sigtool --info $(ls /var/lib/clamav/daily.cvd /var/lib/clamav/daily.cld 2>/dev/null | head -n 1)' |
  awk -F': *' '$1 == "Version" && !v {v = $2} END {print v}')
[ "$SIGTOOL_VERSION" = "$DB_DAILY_VERSION" ] ||
  fail "sigtool reports daily version '${SIGTOOL_VERSION}', the header says '${DB_DAILY_VERSION}'"

CLAMAV_ENGINE_VERSION=$(docker run --rm --platform "$PLATFORM" --entrypoint clamd "$SIGNATURES_IMAGE" --version |
  awk '{print $2}' | cut -d/ -f1)
DB_DAILY_BUILT=$(iso_time "$DB_DAILY_EPOCH")
DB_AGE=$(($(date +%s) - DB_DAILY_EPOCH))
log "Engine ${CLAMAV_ENGINE_VERSION}; daily ${DB_DAILY_VERSION} built ${DB_DAILY_BUILT} ($((DB_AGE / 3600))h old); main ${DB_MAIN_VERSION}; bytecode ${DB_BYTECODE_VERSION}"

# 3. Freshness gate.
[ "$DB_AGE" -ge -3600 ] || fail "daily database build time is in the future"
[ "$DB_AGE" -le "$MAX_DB_AGE_SECONDS" ] || fail "daily database is older than 48 hours"

# 4. Final image. The signatures stage comes from the build cache, so the database is the one checked above.
log "Building the worker image"
docker buildx build "${BUILD_ARGS[@]}" \
  --build-arg "GIT_REVISION=$GIT_REVISION" \
  --build-arg "CLAMAV_ENGINE_VERSION=$CLAMAV_ENGINE_VERSION" \
  --build-arg "DB_DAILY_VERSION=$DB_DAILY_VERSION" \
  --build-arg "DB_DAILY_BUILT=$DB_DAILY_BUILT" \
  --build-arg "DB_MAIN_VERSION=$DB_MAIN_VERSION" \
  --build-arg "DB_BYTECODE_VERSION=$DB_BYTECODE_VERSION" \
  --load -t "$LOCAL_IMAGE" app/worker

HEADERS=$(read_headers "$LOCAL_IMAGE")
[ "$(header_field daily 3)" = "$DB_DAILY_VERSION" ] || fail "the final image holds a different daily database"

# 5. Smoke tests with the pod's restrictions: non-root, read-only root, no capabilities.
cleanup() { docker rm -f "$SMOKE_CONTAINER" >/dev/null 2>&1 || true; }
trap cleanup EXIT
cleanup
docker run -d --name "$SMOKE_CONTAINER" --platform "$PLATFORM" \
  --read-only --tmpfs /tmp:rw,size=256m --tmpfs /run/clamav:rw,uid=1000,gid=1000,mode=0750 \
  --cap-drop ALL --security-opt no-new-privileges "$LOCAL_IMAGE" >/dev/null

scan() { docker exec "$SMOKE_CONTAINER" clamdscan --config-file=/etc/clamav/clamd.conf --no-summary "$1" 2>&1; }

log "Waiting for clamd to load the database"
for _ in $(seq 1 120); do
  [ "$(docker inspect -f '{{.State.Running}}' "$SMOKE_CONTAINER")" = "true" ] ||
    { docker logs "$SMOKE_CONTAINER" >&2; fail "clamd exited"; }
  scan /etc/hostname >/dev/null && break
  sleep 5
done
scan /etc/hostname >/dev/null || fail "clamd did not become ready in 10 minutes"

FAILURES=0
check() {
  local name=$1 expected_rc=$2 pattern=$3 file=$4 output rc
  set +e; output=$(scan "$file"); rc=$?; set -e
  if [ "$rc" -eq "$expected_rc" ] && grep -qi -- "$pattern" <<<"$output"; then
    log "PASS  $name: $output"
  else
    log "FAIL  $name (exit $rc): $output"; FAILURES=$((FAILURES + 1))
  fi
}

CLAMD_UID=$(docker exec "$SMOKE_CONTAINER" awk '/^Uid:/ {print $2}' /proc/1/status)
if [ "$CLAMD_UID" = "1000" ]; then log "PASS  clamd runs as uid 1000"; else log "FAIL  clamd runs as uid $CLAMD_UID"; FAILURES=$((FAILURES + 1)); fi

docker exec "$SMOKE_CONTAINER" sh -c 'echo "a clean file" > /tmp/clean.txt'
check "clean file" 0 ": OK" /tmp/clean.txt

printf '%s' "$EICAR" | docker exec -i "$SMOKE_CONTAINER" sh -c 'cat > /tmp/eicar.txt'
check "EICAR test file" 1 "Eicar" /tmp/eicar.txt

docker exec "$SMOKE_CONTAINER" sh -c "head -c $SIZE_LIMIT_BYTES /dev/urandom > /tmp/at-limit.bin"
check "file of exactly 50 MiB" 0 ": OK" /tmp/at-limit.bin
docker exec "$SMOKE_CONTAINER" rm /tmp/at-limit.bin

docker exec "$SMOKE_CONTAINER" sh -c "head -c $((SIZE_LIMIT_BYTES + 1)) /dev/urandom > /tmp/over-limit.bin"
check "file 1 byte over 50 MiB" 1 "Heuristics.Limits.Exceeded" /tmp/over-limit.bin

docker exec "$SMOKE_CONTAINER" sh -c '
  cd /tmp &&
  ffmpeg -v error -f lavfi -i testsrc=size=640x480 -frames:v 1 smoke.jpg &&
  ffmpeg -v error -f lavfi -i testsrc=size=640x480 -frames:v 1 smoke.gif &&
  ffmpeg -v error -f lavfi -i testsrc=size=1280x720:rate=25 -t 2 -c:v libx264 -pix_fmt yuv420p smoke.mp4'
set +e
WORKER_CHECK=$(docker exec -i "$SMOKE_CONTAINER" /opt/venv/bin/python - 2>&1 <<'PY'
import pyvips
from media_worker import media
from media_worker.settings import Settings

settings = Settings("us-east-1", "smoke", "smoke", "smoke", "/run/clamav/clamd.sock", "/tmp")
try:
    pyvips.Image.new_from_file("/tmp/smoke.gif")
    print("gif=loaded")
except pyvips.Error:
    print("gif=refused")
for name, outputs in (
    ("thumbnail", media.image_outputs("/tmp/smoke.jpg", media.detect("/tmp/smoke.jpg"), "/tmp", settings)),
    ("poster", media.video_outputs("/tmp/smoke.mp4", media.detect("/tmp/smoke.mp4"), "/tmp", settings)),
):
    image = pyvips.Image.new_from_file(outputs[name][0])
    print(f"{name}={image.width}x{image.height}")

import media_worker.__main__  # imports every worker module
import media_worker.reconcile
print("modules=imported")
PY
)
set -e
for expected in gif=refused thumbnail=512x384 poster=512x288 modules=imported; do
  if grep -qx "$expected" <<<"$WORKER_CHECK"; then
    log "PASS  worker check $expected"
  else
    log "FAIL  worker check $expected: $(paste -sd ' ' - <<<"$WORKER_CHECK")"; FAILURES=$((FAILURES + 1))
  fi
done

if [ -n "$(docker logs "$SMOKE_CONTAINER" 2>&1)" ]; then
  log "PASS  clamd logs to the container output"
else
  log "FAIL  clamd wrote nothing to the container output"; FAILURES=$((FAILURES + 1))
fi

PEAK=$(docker exec "$SMOKE_CONTAINER" cat /sys/fs/cgroup/memory.peak 2>/dev/null || echo "")
[ -z "$PEAK" ] || log "Local peak memory (indicative only): $((PEAK / 1024 / 1024)) MiB"
log "Tools: $(docker exec "$SMOKE_CONTAINER" sh -c 'python3 --version; vips --version; ffmpeg -version | head -n 1' | paste -sd ';' -)"

[ "$FAILURES" -eq 0 ] || fail "$FAILURES smoke test(s) failed; nothing was pushed"

# 6. Push.
terraform -chdir=retained init -input=false -backend-config=backend.hcl >/dev/null
ECR_URL=$(terraform -chdir=retained output -json ecr_repository_urls | jq -r .worker)
REGISTRY=${ECR_URL%%/*}
REPOSITORY=${ECR_URL#*/}
TAG="${GIT_REVISION:0:12}-db${DB_DAILY_VERSION}"

if aws ecr describe-images --region "$REGION" --repository-name "$REPOSITORY" --image-ids "imageTag=$TAG" >/dev/null 2>&1; then
  fail "$ECR_URL:$TAG already exists"
fi

read -r -p "Push ${ECR_URL}:${TAG}? Type yes to continue: " answer
[ "$answer" = "yes" ] || fail "push not approved"

aws ecr get-login-password --region "$REGION" | docker login --username AWS --password-stdin "$REGISTRY" >/dev/null
docker tag "$LOCAL_IMAGE" "$ECR_URL:$TAG"
docker push "$ECR_URL:$TAG"
docker logout "$REGISTRY" >/dev/null

DIGEST=$(aws ecr describe-images --region "$REGION" --repository-name "$REPOSITORY" --image-ids "imageTag=$TAG" \
  --query 'imageDetails[0].imageDigest' --output text)
log "Pushed ${ECR_URL}:${TAG}"
log "Pin this in GitOps: ${ECR_URL}@${DIGEST}"
