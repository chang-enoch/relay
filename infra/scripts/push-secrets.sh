#!/usr/bin/env bash
# Copy the provider keys from backend/.env into the relay/app secret.
# Run once after bootstrap, and again whenever a key changes (then redeploy).
#
# Every key listed in backend/.env.example is written (with the example's value if .env
# lacks it), because the task definition asks for all of them and ECS refuses to start a
# task missing one.
source "$(dirname "$0")/common.sh"

ENV_FILE="${1:-$ROOT/backend/.env}"
[[ -f "$ENV_FILE" ]] || { echo "No $ENV_FILE"; exit 1; }

tmp="$(mktemp)"
trap 'rm -f "$tmp"' EXIT
chmod 600 "$tmp"

python3 - "$ROOT/backend/.env.example" "$ENV_FILE" > "$tmp" <<'PY'
import json, re, sys

def parse(path):
    out = {}
    for line in open(path):
        m = re.match(r"\s*([A-Z][A-Z0-9_]*)\s*=\s*(.*?)\s*$", line)
        if m:
            value = m.group(2)
            if len(value) >= 2 and value[0] == value[-1] and value[0] in "'\"":
                value = value[1:-1]
            out[m.group(1)] = value
    return out

example = parse(sys.argv[1])
keys = [k for k in example if k not in ("DATABASE_URL", "REDIS_URL")]
values = parse(sys.argv[2])
# A key missing from .env takes the example's value (the app's default), not "":
# the container sees every key, and an empty model name would override the default.
json.dump({k: values.get(k, example[k]) for k in keys}, sys.stdout)
print(f"{sum(1 for k in keys if values.get(k))} of {len(keys)} keys set", file=sys.stderr)
PY

aws secretsmanager put-secret-value --secret-id relay/app --secret-string "file://$tmp" \
  --query VersionId --output text >/dev/null
echo "Updated secret relay/app in $AWS_REGION."
