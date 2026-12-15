# The roles live in the retained root; their trust policies only accept these
# service accounts in this cluster. Keep this map in step with the retained one.
locals {
  workloads = {
    api                          = { namespace = "media", service_account = "api" }
    worker                       = { namespace = "media", service_account = "worker" }
    reconciler                   = { namespace = "media", service_account = "reconciler" }
    aws-load-balancer-controller = { namespace = "kube-system", service_account = "aws-load-balancer-controller" }
    external-dns                 = { namespace = "kube-system", service_account = "external-dns" }
    karpenter                    = { namespace = "kube-system", service_account = "karpenter" }
    keda-operator                = { namespace = "keda", service_account = "keda-operator" }
  }
}

data "aws_iam_role" "workload" {
  for_each = local.workloads

  name = "${local.cluster_name}-${each.key}"
}

resource "aws_eks_pod_identity_association" "workload" {
  for_each = local.workloads

  cluster_name    = aws_eks_cluster.main.name
  namespace       = each.value.namespace
  service_account = each.value.service_account
  role_arn        = data.aws_iam_role.workload[each.key].arn
}
