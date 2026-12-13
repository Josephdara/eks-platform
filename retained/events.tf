locals {
  dlq_retention_seconds = 14 * 24 * 3600
}

resource "aws_sqs_queue" "work_dlq" {
  name                      = "${local.name_prefix}-work-dlq"
  message_retention_seconds = local.dlq_retention_seconds
  sqs_managed_sse_enabled   = true
}

# Visibility covers the 60-second ffmpeg timeout plus the scan. Retention stays
# below the DLQ's, because a moved message keeps its original enqueue time.
resource "aws_sqs_queue" "work" {
  name                       = "${local.name_prefix}-work"
  visibility_timeout_seconds = 300
  message_retention_seconds  = 4 * 24 * 3600
  receive_wait_time_seconds  = 20
  sqs_managed_sse_enabled    = true

  redrive_policy = jsonencode({
    deadLetterTargetArn = aws_sqs_queue.work_dlq.arn
    maxReceiveCount     = 5
  })
}

resource "aws_sqs_queue" "events_dlq" {
  name                      = "${local.name_prefix}-events-dlq"
  message_retention_seconds = local.dlq_retention_seconds
  sqs_managed_sse_enabled   = true
}

resource "aws_cloudwatch_event_rule" "asset_uploaded" {
  name        = "${local.name_prefix}-asset-uploaded"
  description = "New objects under incoming/ in the asset bucket"

  event_pattern = jsonencode({
    source      = ["aws.s3"]
    detail-type = ["Object Created"]
    detail = {
      bucket = { name = [aws_s3_bucket.assets.id] }
      object = { key = [{ prefix = "incoming/" }] }
    }
  })
}

resource "aws_cloudwatch_event_target" "work_queue" {
  rule = aws_cloudwatch_event_rule.asset_uploaded.name
  arn  = aws_sqs_queue.work.arn

  dead_letter_config {
    arn = aws_sqs_queue.events_dlq.arn
  }
}

data "aws_iam_policy_document" "eventbridge_send" {
  for_each = {
    work       = aws_sqs_queue.work.arn
    events_dlq = aws_sqs_queue.events_dlq.arn
  }

  statement {
    sid       = "AllowAssetUploadedRule"
    effect    = "Allow"
    actions   = ["sqs:SendMessage"]
    resources = [each.value]

    principals {
      type        = "Service"
      identifiers = ["events.amazonaws.com"]
    }

    condition {
      test     = "ArnEquals"
      variable = "aws:SourceArn"
      values   = [aws_cloudwatch_event_rule.asset_uploaded.arn]
    }
  }
}

resource "aws_sqs_queue_policy" "work" {
  queue_url = aws_sqs_queue.work.id
  policy    = data.aws_iam_policy_document.eventbridge_send["work"].json
}

resource "aws_sqs_queue_policy" "events_dlq" {
  queue_url = aws_sqs_queue.events_dlq.id
  policy    = data.aws_iam_policy_document.eventbridge_send["events_dlq"].json
}

resource "aws_cloudwatch_metric_alarm" "events_failed_invocations" {
  alarm_name          = "${local.name_prefix}-asset-uploaded-failed-invocations"
  alarm_description   = "EventBridge could not deliver an upload event to the work queue"
  namespace           = "AWS/Events"
  metric_name         = "FailedInvocations"
  dimensions          = { RuleName = aws_cloudwatch_event_rule.asset_uploaded.name }
  statistic           = "Sum"
  period              = 300
  evaluation_periods  = 1
  threshold           = 0
  comparison_operator = "GreaterThanThreshold"
  treat_missing_data  = "notBreaching"
}
