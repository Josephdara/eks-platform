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
