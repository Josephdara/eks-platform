locals {
  # The platform root creates the cluster under this name, so the ARN is stable across rebuilds.
  cluster_arn = "arn:${local.partition}:eks:${local.region}:${local.account_id}:cluster/${local.name_prefix}"

  # Each role trusts exactly one service account. The platform root keeps the same map.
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

data "aws_iam_policy_document" "workload_trust" {
  for_each = local.workloads

  statement {
    effect  = "Allow"
    actions = ["sts:AssumeRole", "sts:TagSession"]

    principals {
      type        = "Service"
      identifiers = ["pods.eks.amazonaws.com"]
    }

    condition {
      test     = "StringEquals"
      variable = "aws:RequestTag/eks-cluster-arn"
      values   = [local.cluster_arn]
    }

    condition {
      test     = "StringEquals"
      variable = "aws:RequestTag/kubernetes-namespace"
      values   = [each.value.namespace]
    }

    condition {
      test     = "StringEquals"
      variable = "aws:RequestTag/kubernetes-service-account"
      values   = [each.value.service_account]
    }
  }
}

resource "aws_iam_role" "workload" {
  for_each = local.workloads

  name               = "${local.name_prefix}-${each.key}"
  assume_role_policy = data.aws_iam_policy_document.workload_trust[each.key].json
}

# With Bucket Keys the encryption context is the bucket ARN, so KMS cannot tell
# incoming/ from processed/; the S3 statements carry that split.
data "aws_iam_policy_document" "data_key_via_s3" {
  statement {
    sid       = "DataKeyViaS3"
    effect    = "Allow"
    actions   = ["kms:Decrypt", "kms:GenerateDataKey"]
    resources = [aws_kms_key.data.arn]

    condition {
      test     = "StringEquals"
      variable = "kms:ViaService"
      values   = ["s3.${local.region}.amazonaws.com"]
    }

    condition {
      test     = "StringEquals"
      variable = "kms:EncryptionContext:aws:s3:arn"
      values   = [aws_s3_bucket.assets.arn]
    }
  }
}

data "aws_iam_policy_document" "api" {
  source_policy_documents = [data.aws_iam_policy_document.data_key_via_s3.json]

  statement {
    sid       = "SignUploadForms"
    effect    = "Allow"
    actions   = ["s3:PutObject"]
    resources = ["${aws_s3_bucket.assets.arn}/incoming/*"]
  }

  statement {
    sid       = "SignDownloadLinks"
    effect    = "Allow"
    actions   = ["s3:GetObject"]
    resources = ["${aws_s3_bucket.assets.arn}/processed/*"]
  }

  statement {
    sid       = "AssetRecords"
    effect    = "Allow"
    actions   = ["dynamodb:PutItem", "dynamodb:GetItem", "dynamodb:Query"]
    resources = [aws_dynamodb_table.assets.arn]
  }
}

data "aws_iam_policy_document" "worker" {
  source_policy_documents = [data.aws_iam_policy_document.data_key_via_s3.json]

  statement {
    sid       = "WorkQueue"
    effect    = "Allow"
    actions   = ["sqs:ReceiveMessage", "sqs:DeleteMessage", "sqs:ChangeMessageVisibility"]
    resources = [aws_sqs_queue.work.arn]
  }

  statement {
    sid       = "ReadAndTagUploads"
    effect    = "Allow"
    actions   = ["s3:GetObjectVersion", "s3:PutObjectVersionTagging"]
    resources = ["${aws_s3_bucket.assets.arn}/incoming/*"]
  }

  statement {
    sid       = "WriteDerivatives"
    effect    = "Allow"
    actions   = ["s3:PutObject"]
    resources = ["${aws_s3_bucket.assets.arn}/processed/*"]
  }

  statement {
    sid       = "AssetRecords"
    effect    = "Allow"
    actions   = ["dynamodb:GetItem", "dynamodb:UpdateItem"]
    resources = [aws_dynamodb_table.assets.arn]
  }
}

# Prepares the work DLQ for redrive. It cannot delete, send or redrive messages,
# and needs no KMS: the queues use SSE-SQS and HeadObject reads no object data.
data "aws_iam_policy_document" "reconciler" {
  statement {
    sid       = "ReadDeadLetters"
    effect    = "Allow"
    actions   = ["sqs:ReceiveMessage", "sqs:ChangeMessageVisibility", "sqs:GetQueueAttributes"]
    resources = [aws_sqs_queue.work_dlq.arn]
  }

  statement {
    sid       = "AssetRecords"
    effect    = "Allow"
    actions   = ["dynamodb:GetItem", "dynamodb:UpdateItem"]
    resources = [aws_dynamodb_table.assets.arn]
  }

  statement {
    sid       = "ConfirmUploadVersions"
    effect    = "Allow"
    actions   = ["s3:GetObjectVersion"]
    resources = ["${aws_s3_bucket.assets.arn}/incoming/*"]
  }
}

# Changes only A, AAAA and TXT records (TXT holds ExternalDNS ownership) for
# names in the kept zone.
data "aws_iam_policy_document" "external_dns" {
  statement {
    sid       = "ChangePlatformRecords"
    effect    = "Allow"
    actions   = ["route53:ChangeResourceRecordSets"]
    resources = [aws_route53_zone.platform.arn]

    condition {
      test     = "ForAllValues:StringLike"
      variable = "route53:ChangeResourceRecordSetsNormalizedRecordNames"
      values   = [local.domain_name, "*.${local.domain_name}"]
    }

    condition {
      test     = "ForAllValues:StringEquals"
      variable = "route53:ChangeResourceRecordSetsRecordTypes"
      values   = ["A", "AAAA", "TXT"]
    }

    condition {
      test     = "ForAllValues:StringEquals"
      variable = "route53:ChangeResourceRecordSetsActions"
      values   = ["CREATE", "UPSERT", "DELETE"]
    }
  }

  statement {
    sid       = "ReadPlatformZone"
    effect    = "Allow"
    actions   = ["route53:ListResourceRecordSets", "route53:ListTagsForResources"]
    resources = [aws_route53_zone.platform.arn]
  }

  statement {
    sid       = "FindZones"
    effect    = "Allow"
    actions   = ["route53:ListHostedZones"]
    resources = ["*"]
  }
}

# KEDA's SQS scaler reads only the visible and in-flight message counts.
data "aws_iam_policy_document" "keda_operator" {
  statement {
    sid       = "ReadWorkQueueDepth"
    effect    = "Allow"
    actions   = ["sqs:GetQueueAttributes"]
    resources = [aws_sqs_queue.work.arn]
  }
}

resource "aws_iam_role_policy" "api" {
  name   = "access"
  role   = aws_iam_role.workload["api"].id
  policy = data.aws_iam_policy_document.api.json
}

resource "aws_iam_role_policy" "worker" {
  name   = "access"
  role   = aws_iam_role.workload["worker"].id
  policy = data.aws_iam_policy_document.worker.json
}

resource "aws_iam_role_policy" "reconciler" {
  name   = "access"
  role   = aws_iam_role.workload["reconciler"].id
  policy = data.aws_iam_policy_document.reconciler.json
}

# AWS's published policy for this controller release, stored unchanged so an
# upgrade is a reviewable diff of one file.
resource "aws_iam_role_policy" "aws_load_balancer_controller" {
  name   = "access"
  role   = aws_iam_role.workload["aws-load-balancer-controller"].id
  policy = file("${path.module}/policies/aws-load-balancer-controller-v3.7.1.json")
}

resource "aws_iam_role_policy" "external_dns" {
  name   = "access"
  role   = aws_iam_role.workload["external-dns"].id
  policy = data.aws_iam_policy_document.external_dns.json
}

resource "aws_iam_role_policy" "keda_operator" {
  name   = "access"
  role   = aws_iam_role.workload["keda-operator"].id
  policy = data.aws_iam_policy_document.keda_operator.json
}
