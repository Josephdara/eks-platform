output "zone_name_servers" {
  description = "Add these as NS records for the subdomain at the parent DNS provider"
  value       = aws_route53_zone.platform.name_servers
}

output "zone_id" {
  description = "Route 53 hosted zone ID for ExternalDNS and ACM validation"
  value       = aws_route53_zone.platform.zone_id
}

output "ecr_repository_urls" {
  description = "ECR repository URLs by component"
  value       = { for k, r in aws_ecr_repository.app : k => r.repository_url }
}

output "data_key_arn" {
  description = "KMS data key for the asset bucket"
  value       = aws_kms_key.data.arn
}

output "evidence_bucket_name" {
  description = "Bucket for raw test results and verdicts"
  value       = aws_s3_bucket.evidence.id
}

output "cur_bucket_name" {
  description = "Bucket the CUR 2.0 export writes to"
  value       = aws_s3_bucket.cur.id
}

output "cur_crawler_name" {
  description = "Glue crawler to run once the first export arrives"
  value       = aws_glue_crawler.cur.name
}

output "athena_workgroup" {
  description = "Athena workgroup for cost queries"
  value       = aws_athena_workgroup.cost.name
}

output "asset_bucket_name" {
  description = "Bucket for uploads (incoming/) and derivatives (processed/)"
  value       = aws_s3_bucket.assets.id
}

output "assets_table_name" {
  description = "DynamoDB table holding asset records"
  value       = aws_dynamodb_table.assets.name
}

output "work_queue_url" {
  description = "SQS queue the worker consumes"
  value       = aws_sqs_queue.work.id
}

output "work_dlq_url" {
  description = "Dead-letter queue for work items that exhausted their receives"
  value       = aws_sqs_queue.work_dlq.id
}

output "events_dlq_url" {
  description = "Dead-letter queue for events EventBridge could not deliver"
  value       = aws_sqs_queue.events_dlq.id
}

output "fis_experiment_template_id" {
  description = "FIS experiment that interrupts one Spot worker node"
  value       = aws_fis_experiment_template.spot_interruption.id
}

output "api_role_arn" {
  description = "IAM role the API pods assume through EKS Pod Identity"
  value       = aws_iam_role.workload["api"].arn
}

output "worker_role_arn" {
  description = "IAM role the worker pods assume through EKS Pod Identity"
  value       = aws_iam_role.workload["worker"].arn
}

output "cognito_user_pool_id" {
  description = "User pool whose access tokens the API accepts"
  value       = aws_cognito_user_pool.main.id
}

output "cognito_issuer" {
  description = "Expected iss claim, and the base of the JWKS URL"
  value       = "https://cognito-idp.${local.region}.amazonaws.com/${aws_cognito_user_pool.main.id}"
}

output "cognito_api_client_id" {
  description = "App client whose access tokens the API accepts"
  value       = aws_cognito_user_pool_client.api.id
}

output "cognito_other_client_id" {
  description = "Same pool, wrong client: its tokens must be rejected"
  value       = aws_cognito_user_pool_client.other.id
}

output "cognito_foreign_user_pool_id" {
  description = "Wrong issuer: tokens from this pool must be rejected"
  value       = aws_cognito_user_pool.foreign.id
}

output "cognito_foreign_client_id" {
  description = "App client in the foreign pool"
  value       = aws_cognito_user_pool_client.foreign.id
}

output "api_certificate_arn" {
  description = "ACM certificate for the API hostname"
  value       = aws_acm_certificate_validation.api.certificate_arn
}

output "aws_load_balancer_controller_role_arn" {
  description = "IAM role the AWS Load Balancer Controller assumes through EKS Pod Identity"
  value       = aws_iam_role.workload["aws-load-balancer-controller"].arn
}

output "external_dns_role_arn" {
  description = "IAM role ExternalDNS assumes through EKS Pod Identity"
  value       = aws_iam_role.workload["external-dns"].arn
}

output "reconciler_role_arn" {
  description = "IAM role the DLQ reconciler Job assumes through EKS Pod Identity"
  value       = aws_iam_role.workload["reconciler"].arn
}
