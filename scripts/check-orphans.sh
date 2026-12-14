#!/usr/bin/env bash
# Read-only sweep for platform resources left after teardown.
# Exits 1 if anything is found.
#
# Usage: scripts/check-orphans.sh   (AWS_PROFILE defaults to saa-lab-tf)
set -uo pipefail

REPO_ROOT=$(cd "$(dirname "$0")/.." && pwd)
cd "$REPO_ROOT"

export AWS_PROFILE="${AWS_PROFILE:-saa-lab-tf}"
REGION=us-east-1
CLUSTER=eks-platform
PROJECT_TAG=eks-platform
FOUND=0

check() { # label, then a command that prints IDs
  local label=$1; shift
  local out
  out=$("$@" 2>/dev/null | tr '\t' '\n' | sed '/^$/d;/^None$/d' | sort -u)
  if [ -n "$out" ]; then
    FOUND=1
    printf 'FOUND  %-28s %s\n' "$label" "$(echo "$out" | tr '\n' ' ')"
  else
    printf 'clear  %s\n' "$label"
  fi
}

ec2() { aws ec2 "$@" --region "$REGION" --output text; }

instances() {
  ec2 describe-instances --filters "Name=tag:eks:cluster-name,Values=${CLUSTER}" \
    "Name=instance-state-name,Values=pending,running,stopping,stopped" --query 'Reservations[].Instances[].InstanceId'
  ec2 describe-instances --filters "Name=tag-key,Values=kubernetes.io/cluster/${CLUSTER}" \
    "Name=instance-state-name,Values=pending,running,stopping,stopped" --query 'Reservations[].Instances[].InstanceId'
}

load_balancers() {
  local arns
  arns=$(aws elbv2 describe-load-balancers --region "$REGION" --query 'LoadBalancers[].LoadBalancerArn' --output text)
  [ -n "$arns" ] || return 0
  echo "$arns" | tr '\t' '\n' | xargs -n 20 aws elbv2 describe-tags --region "$REGION" --output text \
    --query "TagDescriptions[?Tags[?(Key=='elbv2.k8s.aws/cluster' && Value=='${CLUSTER}') || Key=='kubernetes.io/cluster/${CLUSTER}']].ResourceArn" --resource-arns
}

enis() { ec2 describe-network-interfaces --filters "Name=tag:cluster.k8s.amazonaws.com/name,Values=${CLUSTER}" --query 'NetworkInterfaces[].NetworkInterfaceId'; }

security_groups() {
  ec2 describe-security-groups --filters "Name=tag-key,Values=kubernetes.io/cluster/${CLUSTER}" --query 'SecurityGroups[].GroupId'
  ec2 describe-security-groups --filters "Name=tag:aws:eks:cluster-name,Values=${CLUSTER}" --query 'SecurityGroups[].GroupId'
  ec2 describe-security-groups --filters "Name=tag:elbv2.k8s.aws/cluster,Values=${CLUSTER}" --query 'SecurityGroups[].GroupId'
}

target_groups() {
  local arns
  arns=$(aws elbv2 describe-target-groups --region "$REGION" --query 'TargetGroups[].TargetGroupArn' --output text)
  [ -n "$arns" ] || return 0
  echo "$arns" | tr '\t' '\n' | xargs -n 20 aws elbv2 describe-tags --region "$REGION" --output text \
    --query "TagDescriptions[?Tags[?Key=='elbv2.k8s.aws/cluster' && Value=='${CLUSTER}']].ResourceArn" --resource-arns
}

volumes() {
  ec2 describe-volumes --filters "Name=tag-key,Values=kubernetes.io/cluster/${CLUSTER}" --query 'Volumes[].VolumeId'
  ec2 describe-volumes --filters "Name=tag:project,Values=${PROJECT_TAG}" --query 'Volumes[].VolumeId'
}

launch_templates() {
  ec2 describe-launch-templates --filters "Name=tag:project,Values=${PROJECT_TAG}" --query 'LaunchTemplates[].LaunchTemplateId'
  ec2 describe-launch-templates --filters "Name=tag:karpenter.k8s.aws/cluster,Values=${CLUSTER}" --query 'LaunchTemplates[].LaunchTemplateId'
  ec2 describe-launch-templates --filters "Name=tag:eks:cluster-name,Values=${CLUSTER}" --query 'LaunchTemplates[].LaunchTemplateId'
}

instance_profiles() {
  aws iam list-instance-profiles --output text \
    --query "InstanceProfiles[?length(Roles[?starts_with(RoleName, '${CLUSTER}')]) > \`0\`].InstanceProfileName"
}

nat_gateways() {
  ec2 describe-nat-gateways --filter "Name=tag:project,Values=${PROJECT_TAG}" \
    "Name=state,Values=pending,available,deleting,failed" --query 'NatGateways[].NatGatewayId'
}

elastic_ips() { ec2 describe-addresses --filters "Name=tag:project,Values=${PROJECT_TAG}" --query 'Addresses[].AllocationId'; }

vpcs() { ec2 describe-vpcs --filters "Name=tag:project,Values=${PROJECT_TAG}" --query 'Vpcs[].VpcId'; }

eks_cluster() { aws eks describe-cluster --name "$CLUSTER" --region "$REGION" --query 'cluster.name' --output text; }

# EKS can recreate its log group, with no expiry, if logs arrive after Terraform deletes it.
log_group() {
  aws logs describe-log-groups --region "$REGION" --log-group-name-prefix "/aws/eks/${CLUSTER}/" \
    --query 'logGroups[].logGroupName' --output text
}

# The zone and its certificate validation CNAME are retained. ExternalDNS can
# only write A, AAAA and TXT records, so those are what a teardown can leave.
dns_records() {
  local zone_id
  zone_id=$(terraform -chdir=retained output -raw zone_id 2>/dev/null) || return 0
  aws route53 list-resource-record-sets --hosted-zone-id "$zone_id" --output text \
    --query "ResourceRecordSets[?Type=='A' || Type=='AAAA' || Type=='TXT'].[join(' ', [Type, Name])]"
}

echo "Orphan check for cluster ${CLUSTER} in ${REGION}"
check "EKS cluster" eks_cluster
check "EC2 instances" instances
check "Load balancers" load_balancers
check "Target groups" target_groups
check "Network interfaces" enis
check "Security groups" security_groups
check "EBS volumes" volumes
check "Launch templates" launch_templates
check "Instance profiles" instance_profiles
check "NAT gateways" nat_gateways
check "Elastic IPs" elastic_ips
check "VPCs" vpcs
check "Log groups" log_group
check "ExternalDNS records" dns_records

if [ "$FOUND" -eq 0 ]; then
  echo "No orphaned resources found."
else
  echo "Orphaned resources found: they keep billing or block the next teardown."
  exit 1
fi
