# Cost reporting: cost allocation tags, a CUR 2.0 export to S3, and Athena over it.

locals {
  cost_allocation_tags = toset(["project", "env", "repo"])

  cur_export_name = "${local.name_prefix}-cur"
  cur_prefix      = "cur"

  # Columns of COST_AND_USAGE_REPORT that the cost report uses. Names come from
  # the Data Exports GetTable API for the table configuration below.
  cur_columns = [
    # Line identity and billing period
    "identity_line_item_id",
    "identity_time_interval",
    "bill_billing_period_start_date",
    "bill_bill_type",

    # What was charged, for which resource, when and how much
    "line_item_line_item_type",
    "line_item_usage_start_date",
    "line_item_usage_end_date",
    "line_item_product_code",
    "line_item_usage_type",
    "line_item_operation",
    "line_item_availability_zone",
    "line_item_resource_id",
    "line_item_usage_amount",
    "line_item_unblended_cost",
    "line_item_currency_code",
    "line_item_line_item_description",

    # Product grouping and instance sizes
    "product_region_code",
    "product_instance_type",
    "product_product_family",

    # On-Demand equivalent, for Spot savings
    "pricing_term",
    "pricing_unit",
    "pricing_public_on_demand_cost",

    # EKS split cost allocation: pod-level cost and idle node share
    "split_line_item_split_usage_ratio",
    "split_line_item_actual_usage",
    "split_line_item_reserved_usage",
    "split_line_item_split_usage",
    "split_line_item_split_cost",
    "split_line_item_unused_cost",
    "split_line_item_public_on_demand_split_cost",
    "split_line_item_public_on_demand_unused_cost",
    "split_line_item_parent_resource_id",

    # Cost allocation tags and Kubernetes labels
    "resource_tags",
    "tags",
  ]
}

resource "aws_ce_cost_allocation_tag" "this" {
  for_each = local.cost_allocation_tags

  tag_key = each.key
  status  = "Active"
}

# Export destination bucket

resource "aws_s3_bucket" "cur" {
  bucket = "${local.name_prefix}-cur-${local.bucket_suffix}"

  lifecycle {
    prevent_destroy = true
  }
}

resource "aws_s3_bucket_ownership_controls" "cur" {
  bucket = aws_s3_bucket.cur.id

  rule {
    object_ownership = "BucketOwnerEnforced"
  }
}

resource "aws_s3_bucket_versioning" "cur" {
  bucket = aws_s3_bucket.cur.id

  versioning_configuration {
    status = "Enabled"
  }
}

resource "aws_s3_bucket_lifecycle_configuration" "cur" {
  bucket = aws_s3_bucket.cur.id

  rule {
    id     = "expire-athena-results"
    status = "Enabled"

    filter {
      prefix = "athena-results/"
    }

    expiration {
      days = 7
    }
  }

  # The export overwrites each billing period's files, so old versions pile up.
  rule {
    id     = "expire-noncurrent-versions"
    status = "Enabled"

    filter {}

    noncurrent_version_expiration {
      noncurrent_days = 7
    }

    abort_incomplete_multipart_upload {
      days_after_initiation = 1
    }
  }

  depends_on = [aws_s3_bucket_versioning.cur]
}

resource "aws_s3_bucket_public_access_block" "cur" {
  bucket = aws_s3_bucket.cur.id

  block_public_acls       = true
  block_public_policy     = true
  ignore_public_acls      = true
  restrict_public_buckets = true
}

resource "aws_s3_bucket_server_side_encryption_configuration" "cur" {
  bucket = aws_s3_bucket.cur.id

  rule {
    apply_server_side_encryption_by_default {
      sse_algorithm = "AES256"
    }
  }
}

data "aws_iam_policy_document" "cur" {
  statement {
    sid       = "DenyInsecureTransport"
    effect    = "Deny"
    actions   = ["s3:*"]
    resources = [aws_s3_bucket.cur.arn, "${aws_s3_bucket.cur.arn}/*"]

    principals {
      type        = "*"
      identifiers = ["*"]
    }

    condition {
      test     = "Bool"
      variable = "aws:SecureTransport"
      values   = ["false"]
    }
  }

  # From the AWS Data Exports documentation for destination buckets.
  statement {
    sid       = "EnableAWSDataExportsToWriteToS3"
    effect    = "Allow"
    actions   = ["s3:PutObject"]
    resources = ["${aws_s3_bucket.cur.arn}/*"]

    principals {
      type        = "Service"
      identifiers = ["bcm-data-exports.amazonaws.com"]
    }

    condition {
      test     = "ArnLike"
      variable = "aws:SourceArn"
      values   = ["arn:${local.partition}:bcm-data-exports:us-east-1:${local.account_id}:export/*"]
    }

    condition {
      test     = "StringEquals"
      variable = "aws:SourceAccount"
      values   = [local.account_id]
    }
  }
}

resource "aws_s3_bucket_policy" "cur" {
  bucket = aws_s3_bucket.cur.id
  policy = data.aws_iam_policy_document.cur.json

  depends_on = [aws_s3_bucket_public_access_block.cur]
}

# CUR 2.0 export

resource "aws_bcmdataexports_export" "cur" {
  export {
    name        = local.cur_export_name
    description = "Hourly CUR 2.0 with resource IDs and EKS split cost allocation data"

    data_query {
      query_statement = "SELECT ${join(", ", local.cur_columns)} FROM COST_AND_USAGE_REPORT"

      table_configurations = {
        COST_AND_USAGE_REPORT = {
          BILLING_VIEW_ARN                      = "arn:${local.partition}:billing::${local.account_id}:billingview/primary"
          TIME_GRANULARITY                      = "HOURLY"
          INCLUDE_RESOURCES                     = "TRUE"
          INCLUDE_SPLIT_COST_ALLOCATION_DATA    = "TRUE"
          INCLUDE_MANUAL_DISCOUNT_COMPATIBILITY = "FALSE"
          INCLUDE_CAPACITY_RESERVATION_DATA     = "FALSE"
          INCLUDE_IAM_PRINCIPAL_DATA            = "FALSE"
          INCLUDE_STANDARDIZED_COST_AND_RATE    = "FALSE"
        }
      }
    }

    destination_configurations {
      s3_destination {
        s3_bucket = aws_s3_bucket.cur.bucket
        s3_prefix = local.cur_prefix
        s3_region = local.region

        s3_output_configurations {
          format      = "PARQUET"
          compression = "PARQUET"
          output_type = "CUSTOM"
          # One copy per billing period, so Athena never counts a cost twice.
          overwrite = "OVERWRITE_REPORT"
        }
      }
    }

    refresh_cadence {
      frequency = "SYNCHRONOUS"
    }
  }

  depends_on = [aws_s3_bucket_policy.cur]
}

# Athena over the export

resource "aws_glue_catalog_database" "cur" {
  name        = "eks_platform_cur"
  description = "CUR 2.0 export for eks-platform cost reporting"
}

data "aws_iam_policy_document" "crawler_trust" {
  statement {
    effect  = "Allow"
    actions = ["sts:AssumeRole"]

    principals {
      type        = "Service"
      identifiers = ["glue.amazonaws.com"]
    }
  }
}

resource "aws_iam_role" "cur_crawler" {
  name               = "${local.name_prefix}-cur-crawler"
  assume_role_policy = data.aws_iam_policy_document.crawler_trust.json
}

resource "aws_iam_role_policy_attachment" "cur_crawler_service" {
  role       = aws_iam_role.cur_crawler.name
  policy_arn = "arn:${local.partition}:iam::aws:policy/service-role/AWSGlueServiceRole"
}

data "aws_iam_policy_document" "cur_crawler_read" {
  statement {
    sid       = "ListExportPrefix"
    effect    = "Allow"
    actions   = ["s3:ListBucket"]
    resources = [aws_s3_bucket.cur.arn]

    condition {
      test     = "StringLike"
      variable = "s3:prefix"
      values   = ["${local.cur_prefix}/*"]
    }
  }

  statement {
    sid       = "ReadExportObjects"
    effect    = "Allow"
    actions   = ["s3:GetObject"]
    resources = ["${aws_s3_bucket.cur.arn}/${local.cur_prefix}/*"]
  }
}

resource "aws_iam_role_policy" "cur_crawler_read" {
  name   = "read-cur-export"
  role   = aws_iam_role.cur_crawler.id
  policy = data.aws_iam_policy_document.cur_crawler_read.json
}

# No schedule: run it on demand once the first export has arrived.
resource "aws_glue_crawler" "cur" {
  name          = "${local.name_prefix}-cur"
  role          = aws_iam_role.cur_crawler.arn
  database_name = aws_glue_catalog_database.cur.name
  table_prefix  = "cur_"

  s3_target {
    path       = "s3://${aws_s3_bucket.cur.bucket}/${local.cur_prefix}/${local.cur_export_name}/"
    exclusions = ["metadata/**"]
  }

  schema_change_policy {
    update_behavior = "UPDATE_IN_DATABASE"
    delete_behavior = "LOG"
  }
}

resource "aws_athena_workgroup" "cost" {
  name          = "${local.name_prefix}-cost"
  description   = "Cost queries over the CUR 2.0 export"
  force_destroy = false

  configuration {
    enforce_workgroup_configuration    = true
    publish_cloudwatch_metrics_enabled = true
    bytes_scanned_cutoff_per_query     = 1073741824 # 1 GiB

    result_configuration {
      output_location = "s3://${aws_s3_bucket.cur.bucket}/athena-results/"

      encryption_configuration {
        encryption_option = "SSE_S3"
      }
    }
  }
}
