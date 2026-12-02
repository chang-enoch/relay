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

# ---------------------------------------------------------------- GitHub Actions

# GitHub's OIDC tokens let workflows assume a role directly: no AWS keys stored in GitHub.
# The repository as GitHub's OIDC token names it. With immutable subject claims (GitHub's
# default for new repositories) that is owner@id/repo@id, so a renamed or re-created
# repository with the same name can't inherit access. Check yours with:
#   gh api repos/OWNER/REPO/actions/oidc/customization/sub
variable "github_subject_prefix" {
  type    = string
  default = "repo:chang-enoch@131577622/relay@1450856644"
}

resource "aws_iam_openid_connect_provider" "github" {
  url            = "https://token.actions.githubusercontent.com"
  client_id_list = ["sts.amazonaws.com"]
}

# Assumable only by workflows running on this repository's main branch
# (not pull requests, not forks, not other branches).
resource "aws_iam_role" "github_deploy" {
  name                 = "relay-github-deploy"
  max_session_duration = 7200
  assume_role_policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Effect    = "Allow"
      Action    = "sts:AssumeRoleWithWebIdentity"
      Principal = { Federated = aws_iam_openid_connect_provider.github.arn }
      Condition = {
        StringEquals = {
          "token.actions.githubusercontent.com:aud" = "sts.amazonaws.com"
          "token.actions.githubusercontent.com:sub" = "${var.github_subject_prefix}:ref:refs/heads/main"
        }
      }
    }]
  })
}

locals {
  account_id = data.aws_caller_identity.current.account_id
}

# The services the app stack is built from, and nothing else: regional ones only in the
# stack's region; S3, secrets and the image repository only under relay names...
resource "aws_iam_role_policy" "github_services" {
  name = "deploy-relay-app-stack"
  role = aws_iam_role.github_deploy.id
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      {
        Sid    = "AppStackServices"
        Effect = "Allow"
        Action = ["ec2:*", "ecs:*", "elasticloadbalancing:*", "rds:*", "elasticache:*", "logs:*",
        "cloudwatch:*", "sns:*"]
        Resource  = "*"
        Condition = { StringEquals = { "aws:RequestedRegion" = var.region } }
      },
      {
        Sid      = "CloudFront" # global: no region to pin
        Effect   = "Allow"
        Action   = "cloudfront:*"
        Resource = "*"
      },
      {
        Sid      = "Buckets" # the Terraform state and the frontend
        Effect   = "Allow"
        Action   = "s3:*"
        Resource = ["arn:aws:s3:::relay-*", "arn:aws:s3:::relay-*/*"]
      },
      {
        Sid      = "Secrets"
        Effect   = "Allow"
        Action   = "secretsmanager:*"
        Resource = "arn:aws:secretsmanager:${var.region}:${local.account_id}:secret:relay/*"
      },
      {
        Sid      = "EcrLogin"
        Effect   = "Allow"
        Action   = "ecr:GetAuthorizationToken"
        Resource = "*"
      },
      {
        Sid      = "EcrPush"
        Effect   = "Allow"
        Action   = "ecr:*"
        Resource = aws_ecr_repository.api.arn
      },
    ]
  })
}

# ...and, for IAM, only the app stack's two relay-ecs-* roles (the deploy role can't edit
# itself), with the only attachable managed policy pinned to the ECS execution policy.
resource "aws_iam_role_policy" "github_iam" {
  name = "manage-relay-ecs-roles"
  role = aws_iam_role.github_deploy.id
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      {
        Sid    = "EcsRoles"
        Effect = "Allow"
        Action = [
          "iam:CreateRole", "iam:DeleteRole", "iam:GetRole", "iam:UpdateRole", "iam:TagRole", "iam:UntagRole",
          "iam:UpdateAssumeRolePolicy", "iam:PutRolePolicy", "iam:DeleteRolePolicy", "iam:GetRolePolicy",
          "iam:ListRolePolicies", "iam:ListAttachedRolePolicies", "iam:ListInstanceProfilesForRole", "iam:PassRole",
        ]
        Resource = "arn:aws:iam::${local.account_id}:role/relay-ecs-*"
      },
      {
        Sid      = "EcsRolePolicies"
        Effect   = "Allow"
        Action   = ["iam:AttachRolePolicy", "iam:DetachRolePolicy"]
        Resource = "arn:aws:iam::${local.account_id}:role/relay-ecs-*"
        Condition = {
          ArnEquals = { "iam:PolicyARN" = "arn:aws:iam::aws:policy/service-role/AmazonECSTaskExecutionRolePolicy" }
        }
      },
      {
        Sid      = "ServiceLinkedRoles" # created on first use of each service in an account
        Effect   = "Allow"
        Action   = "iam:CreateServiceLinkedRole"
        Resource = "*"
        Condition = {
          StringEquals = { "iam:AWSServiceName" = [
            "ecs.amazonaws.com", "elasticloadbalancing.amazonaws.com", "rds.amazonaws.com",
            "elasticache.amazonaws.com",
          ] }
        }
      },
    ]
  })
}

output "github_deploy_role_arn" { value = aws_iam_role.github_deploy.arn }
