# Kept across sessions so a rebuild does not wait for validation. ACM renews
# automatically only while the certificate is in use by an AWS service, and the
# ALB exists only during sessions, so an expired certificate is replaced with
#   terraform -chdir=retained apply -replace=aws_acm_certificate.api
# The validation record stays in the zone, so the new certificate validates quickly.
resource "aws_acm_certificate" "api" {
  domain_name       = "api.${local.domain_name}"
  validation_method = "DNS"

  lifecycle {
    create_before_destroy = true
  }
}

resource "aws_route53_record" "api_certificate_validation" {
  for_each = {
    for option in aws_acm_certificate.api.domain_validation_options : option.domain_name => option
  }

  zone_id         = aws_route53_zone.platform.zone_id
  name            = each.value.resource_record_name
  type            = each.value.resource_record_type
  records         = [each.value.resource_record_value]
  ttl             = 300
  allow_overwrite = true
}

resource "aws_acm_certificate_validation" "api" {
  certificate_arn         = aws_acm_certificate.api.arn
  validation_record_fqdns = [for record in aws_route53_record.api_certificate_validation : record.fqdn]
}
