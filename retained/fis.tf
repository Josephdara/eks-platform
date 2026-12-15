# Interrupts one Spot worker node to prove a busy job survives a Spot reclaim.
# Starting an experiment is a manual step; the template costs nothing at rest.
resource "aws_iam_role" "fis" {
  name = "${local.name_prefix}-fis"

  assume_role_policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Effect    = "Allow"
      Principal = { Service = "fis.amazonaws.com" }
      Action    = "sts:AssumeRole"
      Condition = {
        StringEquals = { "aws:SourceAccount" = local.account_id }
        ArnLike      = { "aws:SourceArn" = "arn:${local.partition}:fis:${local.region}:${local.account_id}:experiment/*" }
      }
    }]
  })
}

# Only Karpenter's worker nodes can be interrupted, never the system nodes.
data "aws_iam_policy_document" "fis" {
  statement {
    sid       = "InterruptWorkerSpotNodes"
    effect    = "Allow"
    actions   = ["ec2:SendSpotInstanceInterruptions"]
    resources = ["arn:${local.partition}:ec2:${local.region}:${local.account_id}:instance/*"]

    condition {
      test     = "StringEquals"
      variable = "aws:ResourceTag/karpenter.sh/nodepool"
      values   = ["workers"]
    }
  }

  statement {
    sid       = "FindTargets"
    effect    = "Allow"
    actions   = ["ec2:DescribeInstances"]
    resources = ["*"]
  }
}

resource "aws_iam_role_policy" "fis" {
  name   = "access"
  role   = aws_iam_role.fis.id
  policy = data.aws_iam_policy_document.fis.json
}

resource "aws_fis_experiment_template" "spot_interruption" {
  description = "Interrupt one Spot worker node with a two-minute notice"
  role_arn    = aws_iam_role.fis.arn

  action {
    name      = "interrupt-one-worker-node"
    action_id = "aws:ec2:send-spot-instance-interruptions"

    parameter {
      key   = "durationBeforeInterruption"
      value = "PT2M"
    }

    target {
      key   = "SpotInstances"
      value = "worker-nodes"
    }
  }

  target {
    name           = "worker-nodes"
    resource_type  = "aws:ec2:spot-instance"
    selection_mode = "COUNT(1)"

    resource_tag {
      key   = "karpenter.sh/nodepool"
      value = "workers"
    }

    resource_tag {
      key   = "eks:eks-cluster-name"
      value = local.name_prefix
    }
  }

  # No matching node fails the experiment instead of touching anything else.
  experiment_options {
    account_targeting            = "single-account"
    empty_target_resolution_mode = "fail"
  }

  stop_condition {
    source = "none"
  }

  tags = {
    Name = "${local.name_prefix}-spot-interruption"
  }
}
