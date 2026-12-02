# Shared settings for the infra scripts. Sourced, not run.
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
export AWS_REGION="${AWS_REGION:-us-east-2}"
export AWS_DEFAULT_REGION="$AWS_REGION"
ACCOUNT="$(aws sts get-caller-identity --query Account --output text)"
STATE_BUCKET="relay-tfstate-${ACCOUNT}"
REPO="${ACCOUNT}.dkr.ecr.${AWS_REGION}.amazonaws.com/relay-api"
APP_DIR="$ROOT/infra/app"

step() { printf '\n\033[1m==> %s\033[0m\n' "$*"; }

tf_init() {
  terraform -chdir="$APP_DIR" init -input=false -reconfigure \
    -backend-config="bucket=${STATE_BUCKET}" -backend-config="region=${AWS_REGION}" >/dev/null
}
