locals {
  # Values a reader must replace for their own account.
  domain_name = "eks.josephdara.com"

  name_prefix = "eks-platform"
  account_id  = data.aws_caller_identity.current.account_id
  region      = data.aws_region.current.region
  partition   = data.aws_partition.current.partition

  bucket_suffix = "${local.account_id}-${local.region}"
}
