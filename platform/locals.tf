locals {
  cluster_name       = "eks-platform"
  kubernetes_version = "1.37"

  region    = data.aws_region.current.region
  partition = data.aws_partition.current.partition

  vpc_cidr = "10.40.0.0/16"

  # Zone IDs, not names: names map to different zones in each account.
  # use1-az3 is left out because it offers none of the node instance types.
  zones = {
    az1 = { zone_id = "use1-az1", public_cidr = "10.40.0.0/24", private_cidr = "10.40.32.0/19" }
    az2 = { zone_id = "use1-az2", public_cidr = "10.40.1.0/24", private_cidr = "10.40.64.0/19" }
  }

  # The single NAT gateway lives in this zone.
  nat_zone = "az1"

  system_instance_types = ["m6i.large"]
  system_node_count     = 2

  # Default versions for Kubernetes 1.37 at the time of writing.
  addon_versions = {
    vpc-cni                = "v1.23.3-eksbuild.2"
    kube-proxy             = "v1.37.0-eksbuild.45"
    eks-pod-identity-agent = "v1.4.1-eksbuild.3"
    coredns                = "v1.14.7-eksbuild.42"
  }
}
