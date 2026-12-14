#!/usr/bin/env bash
# Builds the API image, checks it locally, and pushes it to ECR after you approve.
#
# Usage: scripts/build-api-image.sh   (AWS_PROFILE defaults to saa-lab-tf)
set -euo pipefail

REPO_ROOT=$(cd "$(dirname "$0")/.." && pwd)
cd "$REPO_ROOT"

export AWS_PROFILE="${AWS_PROFILE:-saa-lab-tf}"
REGION=us-east-1
PLATFORM=linux/amd64
PYTHON_BASE_TAG=python:3.13-slim
LOCAL_IMAGE=eks-platform-api:local
SMOKE_CONTAINER=eks-platform-api-smoke
SMOKE_PORT=18080

log() { printf '%s  %s\n' "$(date -u +%H:%M:%S)" "$*"; }
fail() { printf 'ERROR: %s\n' "$*" >&2; exit 1; }

# 1. Preflight: the revision label must describe exactly what is built.
docker info >/dev/null 2>&1 || fail "Docker is not running"
GIT_REVISION=$(git rev-parse HEAD)
REMOTE_REVISION=$(git ls-remote origin refs/heads/main 2>/dev/null | cut -f1)
[ "$GIT_REVISION" = "$REMOTE_REVISION" ] ||
  fail "local HEAD ${GIT_REVISION:0:7} differs from origin/main ${REMOTE_REVISION:0:7}"
[ -z "$(git status --porcelain -- app/api)" ] || fail "app/api has uncommitted changes"

BASE_DIGEST=$(docker buildx imagetools inspect "$PYTHON_BASE_TAG" | awk '/^Digest:/ && !d {d = $2} END {print d}')
[[ "$BASE_DIGEST" == sha256:* ]] || fail "could not resolve the digest of $PYTHON_BASE_TAG"
PYTHON_BASE="${PYTHON_BASE_TAG}@${BASE_DIGEST}"
log "Base: $PYTHON_BASE"

# 2. Build.
docker buildx build --platform "$PLATFORM" \
  --build-arg "PYTHON_BASE=$PYTHON_BASE" \
  --build-arg "GIT_REVISION=$GIT_REVISION" \
  --load -t "$LOCAL_IMAGE" app/api

# 3. Smoke tests with the pod's restrictions: non-root, read-only root, no capabilities.
cleanup() { docker rm -f "$SMOKE_CONTAINER" >/dev/null 2>&1 || true; }
trap cleanup EXIT
cleanup
docker run -d --name "$SMOKE_CONTAINER" --platform "$PLATFORM" \
  --read-only --tmpfs /tmp:rw,size=16m \
  --cap-drop ALL --security-opt no-new-privileges \
  -e AWS_REGION="$REGION" -e ASSETS_TABLE=smoke -e ASSET_BUCKET=smoke \
  -e COGNITO_ISSUER="https://cognito-idp.${REGION}.amazonaws.com/${REGION}_smoke" -e COGNITO_CLIENT_ID=smoke \
  -p "127.0.0.1:${SMOKE_PORT}:8080" "$LOCAL_IMAGE" >/dev/null

HEALTH=""
for _ in $(seq 1 30); do
  [ "$(docker inspect -f '{{.State.Running}}' "$SMOKE_CONTAINER")" = "true" ] ||
    { docker logs "$SMOKE_CONTAINER" >&2; fail "the API exited"; }
  HEALTH=$(curl -fsS "http://127.0.0.1:${SMOKE_PORT}/healthz" 2>/dev/null) && break
  sleep 1
done

FAILURES=0
if [ "$HEALTH" = '{"status":"ok"}' ]; then log "PASS  /healthz answers"; else log "FAIL  /healthz returned '${HEALTH}'"; FAILURES=$((FAILURES + 1)); fi

API_UID=$(docker exec "$SMOKE_CONTAINER" sh -c 'grep "^Uid:" /proc/1/status' | awk '{print $2}')
if [ "$API_UID" = "1000" ]; then log "PASS  the API runs as uid 1000"; else log "FAIL  the API runs as uid $API_UID"; FAILURES=$((FAILURES + 1)); fi

NO_TOKEN=$(curl -s -o /dev/null -w '%{http_code}' "http://127.0.0.1:${SMOKE_PORT}/assets")
if [ "$NO_TOKEN" = "401" ]; then log "PASS  /assets without a token is refused"; else log "FAIL  /assets without a token returned $NO_TOKEN"; FAILURES=$((FAILURES + 1)); fi

RS256=$(docker exec "$SMOKE_CONTAINER" python -c 'import jwt.algorithms as a; print(a.has_crypto and "RS256" in a.get_default_algorithms())')
if [ "$RS256" = "True" ]; then log "PASS  RS256 verification is available"; else log "FAIL  RS256 verification is missing"; FAILURES=$((FAILURES + 1)); fi

log "Python $(docker exec "$SMOKE_CONTAINER" python -c 'import platform; print(platform.python_version())')"
[ "$FAILURES" -eq 0 ] || fail "$FAILURES smoke test(s) failed; nothing was pushed"

# 4. Push.
terraform -chdir=retained init -input=false -backend-config=backend.hcl >/dev/null
ECR_URL=$(terraform -chdir=retained output -json ecr_repository_urls | jq -r .api)
REGISTRY=${ECR_URL%%/*}
REPOSITORY=${ECR_URL#*/}
TAG="${GIT_REVISION:0:12}"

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
