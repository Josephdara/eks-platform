#!/usr/bin/env bash
# Ends a lab session. Removes what controllers created outside Terraform state,
# in order, then destroys the platform root. Retained resources are not touched.
#
# Usage: scripts/down.sh          (AWS_PROFILE defaults to saa-lab-tf)
set -euo pipefail

REPO_ROOT=$(cd "$(dirname "$0")/.." && pwd)
cd "$REPO_ROOT"

export AWS_PROFILE="${AWS_PROFILE:-saa-lab-tf}"
REGION=us-east-1
CLUSTER=eks-platform
CONTEXT=eks-platform
WAIT_SECONDS=600

log() { printf '%s  %s\n' "$(date -u +%H:%M:%S)" "$*"; }
fail() { printf 'ERROR: %s\n' "$*" >&2; exit 1; }
k() { kubectl --context "$CONTEXT" "$@"; }

wait_until_empty() { # description, command that prints remaining items
  local what=$1; shift
  local deadline=$(( $(date +%s) + WAIT_SECONDS ))
  while [ -n "$("$@")" ]; do
    [ "$(date +%s)" -lt "$deadline" ] || fail "timed out waiting for ${what} to be removed"
    sleep 10
  done
  log "No ${what} left"
}

# For leftovers that cost nothing: the orphan check lists them afterwards.
wait_or_warn() { # description, command that prints remaining items
  local what=$1; shift
  local deadline=$(( $(date +%s) + WAIT_SECONDS ))
  while [ -n "$("$@")" ]; do
    if [ "$(date +%s)" -ge "$deadline" ]; then
      log "WARNING: ${what} still present after ${WAIT_SECONDS}s; continuing"
      return 0
    fi
    sleep 10
  done
  log "No ${what} left"
}

controller_load_balancers() {
  local arns
  arns=$(aws elbv2 describe-load-balancers --region "$REGION" --query 'LoadBalancers[].LoadBalancerArn' --output text)
  [ -n "$arns" ] || return 0
  # describe-tags takes at most 20 ARNs per call.
  echo "$arns" | tr '\t' '\n' | xargs -n 20 aws elbv2 describe-tags --region "$REGION" --output text \
    --query "TagDescriptions[?Tags[?Key=='elbv2.k8s.aws/cluster' && Value=='${CLUSTER}']].ResourceArn" --resource-arns
}

# The controller deletes its backend security group after the ALB is gone. If
# the cluster is destroyed first, the group is left behind and blocks the VPC deletion.
controller_target_groups_and_security_groups() {
  local arns
  arns=$(aws elbv2 describe-target-groups --region "$REGION" --query 'TargetGroups[].TargetGroupArn' --output text)
  if [ -n "$arns" ]; then
    echo "$arns" | tr '\t' '\n' | xargs -n 20 aws elbv2 describe-tags --region "$REGION" --output text \
      --query "TagDescriptions[?Tags[?Key=='elbv2.k8s.aws/cluster' && Value=='${CLUSTER}']].ResourceArn" --resource-arns
  fi
  aws ec2 describe-security-groups --region "$REGION" --output text \
    --filters "Name=tag:elbv2.k8s.aws/cluster,Values=${CLUSTER}" --query 'SecurityGroups[].GroupId'
}

external_dns_records() {
  local zone_id
  zone_id=$(terraform -chdir=retained output -raw zone_id 2>/dev/null) || return 0
  aws route53 list-resource-record-sets --hosted-zone-id "$zone_id" --output text \
    --query "ResourceRecordSets[?Type=='A' || Type=='AAAA' || Type=='TXT'].Name"
}

if aws eks describe-cluster --name "$CLUSTER" --region "$REGION" >/dev/null 2>&1; then
  aws eks update-kubeconfig --name "$CLUSTER" --region "$REGION" --profile "$AWS_PROFILE" --alias "$CONTEXT" >/dev/null

  # 1. Stop Argo CD from recreating anything deleted below.
  log "Stopping Argo CD reconciliation"
  k -n argocd scale statefulset argocd-application-controller --replicas=0 2>/dev/null || true
  k -n argocd scale deployment argocd-applicationset-controller --replicas=0 2>/dev/null || true

  # 2. Ingresses and LoadBalancer Services, then wait for their load balancers to go.
  log "Deleting Ingresses and LoadBalancer Services"
  k delete ingress --all --all-namespaces --wait=true --timeout=10m
  k get services --all-namespaces -o jsonpath='{range .items[?(@.spec.type=="LoadBalancer")]}{.metadata.namespace}{" "}{.metadata.name}{"\n"}{end}' |
    while read -r ns name; do [ -n "$name" ] && k -n "$ns" delete service "$name" --wait=true --timeout=10m; done
  wait_until_empty "controller-created load balancers" controller_load_balancers
  wait_until_empty "controller target groups and security groups" controller_target_groups_and_security_groups
  wait_or_warn "ExternalDNS records" external_dns_records

  # 3. PVCs, then wait for their volumes (reclaim policy Delete) to go.
  log "Deleting PersistentVolumeClaims"
  k delete pvc --all --all-namespaces --wait=true --timeout=10m
  wait_until_empty "PersistentVolumes" k get pv -o name

  # 4. Karpenter: NodePools first, then their nodes, then EC2NodeClasses while the controller still runs.
  if k get crd nodepools.karpenter.sh >/dev/null 2>&1; then
    log "Deleting Karpenter NodePools"
    k delete nodepools --all --wait=true --timeout=10m
    wait_until_empty "Karpenter nodes" k get nodes -l karpenter.sh/nodepool -o name
    k delete ec2nodeclasses --all --wait=true --timeout=10m
  fi
else
  log "Cluster ${CLUSTER} not found; skipping in-cluster cleanup"
fi

# 5. Terraform destroy last. Terraform asks for your yes.
terraform -chdir=platform init -input=false -backend-config=backend.hcl >/dev/null
terraform -chdir=platform destroy -input=false

# 6. Anything left behind keeps billing or blocks the next VPC deletion.
"$REPO_ROOT/scripts/check-orphans.sh"
