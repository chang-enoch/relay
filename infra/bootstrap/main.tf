# One-time, long-lived resources that cost (almost) nothing and must survive
# `deploy` / `destroy` cycles of the app stack:
#   - the S3 bucket holding the app stack's Terraform state
#   - the ECR repository for backend images
#   - the Secrets Manager secret holding the provider API keys
#
# Applied once from a laptop; its own (tiny) state stays local, in this directory.

terraform {
  required_version = ">= 1.10"
  required_providers {
    aws = { source = "hashicorp/aws", version = "~> 6.0" }
  }
}

variable "region" {
  type    = string
  default = "us-east-2" # the only region this account's organization allows
}

provider "aws" {
  region = var.region
  default_tags {
    tags = { Project = "relay", ManagedBy = "terraform", Stack = "bootstrap" }
  }
}

data "aws_caller_identity" "current" {}

# ---------------------------------------------------------------- Terraform state

resource "aws_s3_bucket" "tfstate" {
  bucket = "relay-tfstate-${data.aws_caller_identity.current.account_id}"
}

resource "aws_s3_bucket_versioning" "tfstate" {
  bucket = aws_s3_bucket.tfstate.id
  versioning_configuration { status = "Enabled" } # recover a state file a bad apply mangled
}

resource "aws_s3_bucket_public_access_block" "tfstate" {
  bucket                  = aws_s3_bucket.tfstate.id
  block_public_acls       = true
  block_public_policy     = true
  ignore_public_acls      = true
  restrict_public_buckets = true
}

resource "aws_s3_bucket_lifecycle_configuration" "tfstate" {
  bucket = aws_s3_bucket.tfstate.id
  rule {
    id     = "expire-old-state-versions"
    status = "Enabled"
    filter {}
    noncurrent_version_expiration { noncurrent_days = 30 }
  }
}

# ---------------------------------------------------------------- container images

resource "aws_ecr_repository" "api" {
  name                 = "relay-api"
  image_tag_mutability = "IMMUTABLE" # a tag (the git commit) always means the same image
  force_delete         = true
  image_scanning_configuration { scan_on_push = true }
}

resource "aws_ecr_lifecycle_policy" "api" {
  repository = aws_ecr_repository.api.name
  policy = jsonencode({
    rules = [{
      rulePriority = 1
      description  = "Keep the 10 most recent images"
      selection    = { tagStatus = "any", countType = "imageCountMoreThan", countNumber = 10 }
      action       = { type = "expire" }
    }]
  })
}

# ---------------------------------------------------------------- provider keys

# Terraform creates the container; the value (a JSON object of the keys in
# backend/.env) is written by infra/scripts/push-secrets.sh, so keys never enter
# Terraform state or the repository.
resource "aws_secretsmanager_secret" "app" {
  name                    = "relay/app"
  description             = "Relay provider API keys and settings (from backend/.env)"
  recovery_window_in_days = 0
}

output "state_bucket" { value = aws_s3_bucket.tfstate.bucket }
output "ecr_repository_url" { value = aws_ecr_repository.api.repository_url }
output "app_secret_arn" { value = aws_secretsmanager_secret.app.arn }
