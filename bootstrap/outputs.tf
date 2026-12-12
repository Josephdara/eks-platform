output "state_bucket_name" {
  description = "Terraform S3 bucket"
  value       = aws_s3_bucket.remote_state.id
}
