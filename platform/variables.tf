variable "admin_cidr" {
  description = "CIDR allowed to reach the public Kubernetes API endpoint, normally your own IP as a /32."
  type        = string

  validation {
    condition     = can(cidrhost(var.admin_cidr, 0))
    error_message = "admin_cidr must be a valid IPv4 CIDR, such as 203.0.113.10/32."
  }
}
