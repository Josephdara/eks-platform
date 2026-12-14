# The API Ingress names this group by its Name tag, so admin_cidr stays out of Git.
# The load balancer controller adds its own backend group for the pod-side rules.
resource "aws_security_group" "api_alb" {
  name        = "${local.cluster_name}-api-alb"
  description = "API load balancer: HTTPS from the admin CIDR only"
  vpc_id      = aws_vpc.main.id

  tags = {
    Name = "${local.cluster_name}-api-alb"
  }
}

resource "aws_vpc_security_group_ingress_rule" "api_alb_https" {
  security_group_id = aws_security_group.api_alb.id
  description       = "HTTPS from the admin CIDR"
  ip_protocol       = "tcp"
  from_port         = 443
  to_port           = 443
  cidr_ipv4         = var.admin_cidr
}

resource "aws_vpc_security_group_egress_rule" "api_alb_to_pods" {
  security_group_id = aws_security_group.api_alb.id
  description       = "Requests and health checks to API pods"
  ip_protocol       = "tcp"
  from_port         = 8080
  to_port           = 8080
  cidr_ipv4         = local.vpc_cidr
}
