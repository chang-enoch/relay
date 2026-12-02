# Relay on AWS: everything that costs money, created and destroyed on demand.
#
#   browser ──HTTPS──▶ CloudFront ─┬─ /*          ─▶ S3 (static frontend, private, OAC)
#                                  └─ /sessions*  ─▶ ALB ─▶ ECS Fargate tasks (2×, ARM64)
#                                     /health                 │        │
#                                                             ▼        ▼
#                                                   RDS Postgres   ElastiCache (Valkey)
#
# Long-lived pieces (state bucket, ECR repository, API-key secret) are in ../bootstrap.
# Usage: infra/scripts/deploy.sh and infra/scripts/destroy.sh.

terraform {
  required_version = ">= 1.10"
  required_providers {
    aws    = { source = "hashicorp/aws", version = "~> 6.0" }
    random = { source = "hashicorp/random", version = "~> 3.6" }
  }
  # bucket and region are passed at init (-backend-config), so no account id is committed.
  backend "s3" {
    key          = "app/terraform.tfstate"
    use_lockfile = true # S3-native state locking
    encrypt      = true
  }
}

provider "aws" {
  region = var.region
  default_tags {
    tags = { Project = var.name, ManagedBy = "terraform", Stack = "app" }
  }
}

data "aws_caller_identity" "current" {}

data "aws_availability_zones" "available" {
  state = "available"
}

# Long-lived resources from ../bootstrap.
data "aws_ecr_repository" "api" {
  name = "relay-api"
}

data "aws_secretsmanager_secret" "app" {
  name = "relay/app"
}

locals {
  azs = slice(data.aws_availability_zones.available.names, 0, 2)

  # Every key in backend/.env.example becomes a container secret, read from the relay/app
  # secret (push-secrets.sh writes all of them). Storage settings come from this stack instead.
  app_secret_keys = [
    for m in regexall("(?m)^([A-Z][A-Z0-9_]*)=", file("${path.module}/../../backend/.env.example")) :
    m[0] if !contains(["DATABASE_URL", "REDIS_URL"], m[0])
  ]
}
