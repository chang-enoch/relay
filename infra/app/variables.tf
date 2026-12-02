variable "region" {
  type    = string
  default = "us-east-2" # the only region this account's organization allows
}

variable "name" {
  description = "Prefix for resource names."
  type        = string
  default     = "relay"
}

variable "image_tag" {
  description = "Backend image tag in ECR (deploy.sh passes the git commit)."
  type        = string
}

variable "api_desired_count" {
  description = "Backend tasks. Two shows cross-instance fan-out; one halves the compute cost."
  type        = number
  default     = 2
}

variable "alarm_email" {
  description = "Optional: email address for CloudWatch alarm notifications (confirm the subscription email)."
  type        = string
  default     = ""
}
