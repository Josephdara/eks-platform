resource "aws_route53_zone" "platform" {
  name          = local.domain_name
  comment       = "eks-platform: API hostname (ExternalDNS) and ACM validation records"
  force_destroy = false

  lifecycle {
    prevent_destroy = true
  }
}
