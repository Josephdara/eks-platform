data "aws_partition" "current" {}

data "aws_region" "current" {}

data "aws_default_tags" "current" {}

data "aws_iam_role" "terraform_admin" {
  name = "terraform-admin"
}
