#!/usr/bin/env bash
# Tear down everything that costs money. The bootstrap stack (state bucket, ECR images,
# API-key secret: well under $1/month) stays, so deploy.sh can bring it all back.
#   infra/scripts/destroy.sh
#   AUTO_APPROVE=1 infra/scripts/destroy.sh
source "$(dirname "$0")/common.sh"

step "Destroying the app stack"
tf_init
# image_tag is required but irrelevant when destroying.
terraform -chdir="$APP_DIR" destroy -input=false ${AUTO_APPROVE:+-auto-approve} -var "image_tag=unused"

step "Done: nothing billable is left running"
