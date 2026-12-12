output "cluster_name" {
  description = "EKS cluster name"
  value       = aws_eks_cluster.main.name
}

output "cluster_endpoint" {
  description = "Kubernetes API endpoint"
  value       = aws_eks_cluster.main.endpoint
}

output "region" {
  description = "AWS Region of the cluster"
  value       = local.region
}

output "vpc_id" {
  description = "VPC ID, passed explicitly to controllers because IMDS hop limit 1 hides it from pods"
  value       = aws_vpc.main.id
}

output "private_subnet_ids" {
  description = "Private subnet IDs by zone key"
  value       = { for k, s in aws_subnet.private : k => s.id }
}

output "public_subnet_ids" {
  description = "Public subnet IDs by zone key"
  value       = { for k, s in aws_subnet.public : k => s.id }
}
