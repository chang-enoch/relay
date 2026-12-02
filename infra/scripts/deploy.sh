#!/usr/bin/env bash
# Build and ship everything: backend image → infrastructure → frontend.
#   infra/scripts/deploy.sh              # asks before changing infrastructure
#   AUTO_APPROVE=1 infra/scripts/deploy.sh
# Takes ~15 minutes from nothing (RDS and CloudFront dominate), ~3 minutes after.
source "$(dirname "$0")/common.sh"

# The image tag is the commit; uncommitted changes get a unique suffix (tags are immutable).
TAG="$(git -C "$ROOT" rev-parse --short=12 HEAD)"
if [[ -n "$(git -C "$ROOT" status --porcelain -- backend)" ]]; then
  TAG="${TAG}-dirty-$(date +%s)"
fi

step "Backend image ${REPO}:${TAG}"
if aws ecr describe-images --repository-name relay-api --image-ids "imageTag=${TAG}" >/dev/null 2>&1; then
  echo "already in ECR"
else
  aws ecr get-login-password | docker login --username AWS --password-stdin "${REPO%%/*}" >/dev/null
  docker buildx build --platform linux/arm64 --provenance=false -t "${REPO}:${TAG}" --push "$ROOT/backend"
fi

step "Infrastructure (terraform apply)"
tf_init
apply() { terraform -chdir="$APP_DIR" apply -input=false ${AUTO_APPROVE:+-auto-approve} -var "image_tag=${TAG}"; }
if ! apply; then
  # Terraform's ElastiCache waiter sometimes errors although the cache came up fine, which
  # marks it tainted (a second apply would rebuild it). If AWS says it's available, keep it.
  status="$(aws elasticache describe-replication-groups --replication-group-id relay \
    --query 'ReplicationGroups[0].Status' --output text 2>/dev/null || true)"
  if [[ "$status" == "available" ]]; then
    terraform -chdir="$APP_DIR" untaint aws_elasticache_replication_group.main 2>/dev/null || true
  fi
  step "Retrying terraform apply once"
  apply
fi

step "Frontend build"
(cd "$ROOT/frontend" && npm ci --no-audit --no-fund >/dev/null && NEXT_PUBLIC_API_URL= NEXT_TELEMETRY_DISABLED=1 npm run build >/dev/null)

BUCKET="$(terraform -chdir="$APP_DIR" output -raw frontend_bucket)"
DIST="$(terraform -chdir="$APP_DIR" output -raw distribution_id)"
URL="$(terraform -chdir="$APP_DIR" output -raw url)"

step "Frontend upload to s3://${BUCKET}"
# Hashed assets never change; pages must always be re-fetched after a deploy.
aws s3 sync "$ROOT/frontend/out/_next/static" "s3://${BUCKET}/_next/static" --delete \
  --cache-control "public, max-age=31536000, immutable" --only-show-errors
aws s3 sync "$ROOT/frontend/out" "s3://${BUCKET}" --delete --exclude "_next/static/*" \
  --cache-control "no-cache" --only-show-errors
aws cloudfront create-invalidation --distribution-id "$DIST" --paths "/*" --query Invalidation.Id --output text >/dev/null

step "Done"
echo "Relay is live at ${URL}"
if [[ -n "${GITHUB_STEP_SUMMARY:-}" ]]; then
  echo "### Relay is live at ${URL} (image \`${TAG}\`)" >> "$GITHUB_STEP_SUMMARY"
fi
echo "(a brand-new CloudFront distribution can take a few minutes to answer everywhere)"
