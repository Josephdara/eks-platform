# The roles live in the retained root; their trust policies only accept these
# service accounts in this cluster.
locals {
  workload_namespace = "media"
  workloads          = toset(["api", "worker", "reconciler"])
}

data "aws_iam_role" "workload" {
  for_each = local.workloads

  name = "${local.cluster_name}-${each.key}"
}

resource "aws_eks_pod_identity_association" "workload" {
  for_each = local.workloads

  cluster_name    = aws_eks_cluster.main.name
  namespace       = local.workload_namespace
  service_account = each.key
  role_arn        = data.aws_iam_role.workload[each.key].arn
}
