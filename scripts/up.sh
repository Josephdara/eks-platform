#!/usr/bin/env bash
# Starts a lab session: platform infrastructure, then Argo CD, then everything in Git.
# Records timings and the Git revision, and uploads them to the evidence bucket.
#
# Usage: scripts/up.sh            (AWS_PROFILE defaults to saa-lab-tf)
set -euo pipefail

REPO_ROOT=$(cd "$(dirname "$0")/.." && pwd)
cd "$REPO_ROOT"

export AWS_PROFILE="${AWS_PROFILE:-saa-lab-tf}"
REGION=us-east-1
CLUSTER=eks-platform
CONTEXT=eks-platform
ARGOCD_CHART_VERSION=10.20.9
ARGOCD_CHART_REPO=https://argoproj.github.io/argo-helm
APP_TIMEOUT_SECONDS=900

log() { printf '%s  %s\n' "$(date -u +%H:%M:%S)" "$*"; }
fail() { printf 'ERROR: %s\n' "$*" >&2; exit 1; }

# 1. Preflight: versions agree, and Argo CD will sync the commit we record.
grep -q "targetRevision: ${ARGOCD_CHART_VERSION}\$" gitops/apps/argocd.yaml ||
  fail "ARGOCD_CHART_VERSION (${ARGOCD_CHART_VERSION}) does not match gitops/apps/argocd.yaml"

GIT_REVISION=$(git rev-parse HEAD)
REMOTE_REVISION=$(git ls-remote origin refs/heads/main 2>/dev/null | cut -f1)
[ -n "$REMOTE_REVISION" ] || fail "no origin/main found: push the repository to GitHub first"
[ "$GIT_REVISION" = "$REMOTE_REVISION" ] ||
  fail "local HEAD ${GIT_REVISION:0:7} differs from origin/main ${REMOTE_REVISION:0:7}: Argo CD syncs origin/main"
[ -z "$(git status --porcelain)" ] || log "WARNING: uncommitted changes are not part of what Argo CD syncs"

# 2. Platform infrastructure. The timer starts after you approve the plan.
terraform -chdir=platform init -input=false -backend-config=backend.hcl >/dev/null
set +e
terraform -chdir=platform plan -input=false -out=tfplan -detailed-exitcode
PLAN_RC=$?
set -e
[ "$PLAN_RC" -ne 1 ] || fail "terraform plan failed"

if [ "$PLAN_RC" -eq 2 ]; then
  read -r -p "Apply this plan? Type yes to continue: " answer
  [ "$answer" = "yes" ] || { rm -f platform/tfplan; fail "plan not approved"; }
  PLATFORM_CHANGED=true
else
  PLATFORM_CHANGED=false
fi

START_EPOCH=$(date +%s)
STARTED_AT=$(date -u +%Y-%m-%dT%H:%M:%SZ)
log "Applying platform (changes: ${PLATFORM_CHANGED})"
terraform -chdir=platform apply -input=false tfplan
rm -f platform/tfplan

aws eks update-kubeconfig --name "$CLUSTER" --region "$REGION" --profile "$AWS_PROFILE" --alias "$CONTEXT" >/dev/null
log "Waiting for nodes to be Ready"
kubectl --context "$CONTEXT" wait --for=condition=Ready nodes --all --timeout=10m >/dev/null
CLUSTER_READY_EPOCH=$(date +%s)
CLUSTER_READY_AT=$(date -u +%Y-%m-%dT%H:%M:%SZ)
log "Cluster ready after $((CLUSTER_READY_EPOCH - START_EPOCH))s"

# 3. Argo CD: the chart is rendered and applied once, then Argo CD manages itself from Git.
# No Helm release is kept: Argo CD renders the same chart itself and takes the objects over.
# The chart's pre-install Job (Redis secret) runs as an ordinary Job; Redis retries until it exists.
if kubectl --context "$CONTEXT" -n argocd get deployment argocd-server >/dev/null 2>&1; then
  log "Argo CD already installed; it manages itself from Git"
else
  log "Installing Argo CD chart ${ARGOCD_CHART_VERSION}"
  kubectl --context "$CONTEXT" create namespace argocd --dry-run=client -o yaml |
    kubectl --context "$CONTEXT" apply -f - >/dev/null
  helm template argocd argo-cd \
    --repo "$ARGOCD_CHART_REPO" --version "$ARGOCD_CHART_VERSION" \
    --namespace argocd --values gitops/bootstrap/argocd-values.yaml |
    kubectl --context "$CONTEXT" apply --server-side --field-manager=argocd-bootstrap \
      --namespace argocd -f - >/dev/null
  for workload in $(kubectl --context "$CONTEXT" -n argocd get deployments,statefulsets -o name); do
    kubectl --context "$CONTEXT" -n argocd rollout status "$workload" --timeout=10m >/dev/null
  done
  log "Argo CD workloads rolled out"
fi
kubectl --context "$CONTEXT" apply -f gitops/bootstrap/root-app.yaml >/dev/null

# 4. Wait until the root Application and every Application in gitops/apps/ are Synced and Healthy.
EXPECTED_APPS="root"
for f in gitops/apps/*.yaml; do
  EXPECTED_APPS="$EXPECTED_APPS $(awk '/^metadata:/{m=1} m && /^  name:/{print $2; exit}' "$f")"
done
log "Waiting for Applications: ${EXPECTED_APPS}"

deadline=$(( $(date +%s) + APP_TIMEOUT_SECONDS ))
while :; do
  pending=""
  for app in $EXPECTED_APPS; do
    state=$(kubectl --context "$CONTEXT" -n argocd get application "$app" \
      -o jsonpath='{.status.sync.status}/{.status.health.status}' 2>/dev/null || true)
    [ "$state" = "Synced/Healthy" ] || pending="$pending $app(${state:-missing})"
  done
  [ -z "$pending" ] && break
  [ "$(date +%s)" -lt "$deadline" ] || fail "timed out waiting for:${pending}"
  sleep 10
done
END_EPOCH=$(date +%s)
FINISHED_AT=$(date -u +%Y-%m-%dT%H:%M:%SZ)
log "All Applications Synced and Healthy after $((END_EPOCH - START_EPOCH))s"

# 5. Results: kept locally under tmp/ (gitignored) and uploaded to the evidence bucket.
mkdir -p tmp/results
RESULT_FILE="tmp/results/bootstrap-$(date -u +%Y%m%dT%H%M%SZ).json"
kubectl --context "$CONTEXT" -n argocd get applications -o json | jq \
  --arg started "$STARTED_AT" --arg ready "$CLUSTER_READY_AT" --arg finished "$FINISHED_AT" \
  --argjson to_ready "$((CLUSTER_READY_EPOCH - START_EPOCH))" \
  --argjson total "$((END_EPOCH - START_EPOCH))" \
  --arg revision "$GIT_REVISION" --argjson changed "$PLATFORM_CHANGED" \
  --arg k8s "$(kubectl --context "$CONTEXT" version -o json | jq -r .serverVersion.gitVersion)" \
  --arg chart "$ARGOCD_CHART_VERSION" \
  '{
     started_at: $started, cluster_ready_at: $ready, finished_at: $finished,
     seconds_to_cluster_ready: $to_ready, seconds_total: $total,
     platform_changed: $changed, git_revision: $revision,
     kubernetes_version: $k8s, argocd_chart_version: $chart,
     applications: [.items[] | {name: .metadata.name, sync: .status.sync.status,
                                health: .status.health.status, revision: .status.sync.revision}]
   }' > "$RESULT_FILE"
log "Results written to ${RESULT_FILE}"

if EVIDENCE_BUCKET=$(terraform -chdir=retained output -raw evidence_bucket_name 2>/dev/null); then
  aws s3 cp "$RESULT_FILE" "s3://${EVIDENCE_BUCKET}/bootstrap/$(basename "$RESULT_FILE")" --only-show-errors &&
    log "Uploaded to s3://${EVIDENCE_BUCKET}/bootstrap/"
else
  log "WARNING: could not read the evidence bucket from retained/; results kept locally only"
fi
