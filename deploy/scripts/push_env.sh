#!/usr/bin/env bash
# Write the secrets and addresses from Terraform into /opt/electoraldrift/.env on both VMs.
# Run from anywhere after "terraform apply":  ./deploy/scripts/push_env.sh
# The app VM keeps its SITE_ADDRESS line; everything else this script manages is rewritten.
set -euo pipefail
cd "$(dirname "$0")/../terraform"
out() { terraform output -raw "$1"; }

APP_IP=$(out app_public_ip);   DATA_IP=$(out data_public_ip)
APP_PRIV=$(out app_private_ip); DB_PASS=$(out postgres_password)   # Terraform keeps the old output name; the value is the MongoDB password
S3_KEY=$(out s3_access_key);   S3_SECRET=$(out s3_secret_key)
S3_ENDPOINT=$(out s3_endpoint); S3_REGION=$(out s3_region); BUCKET=$(out bucket)

S3_LINES="AWS_ACCESS_KEY_ID=${S3_KEY}
AWS_SECRET_ACCESS_KEY=${S3_SECRET}
AWS_DEFAULT_REGION=${S3_REGION}
S3_ENDPOINT=${S3_ENDPOINT}
LAKE_BUCKET=${BUCKET}"

write_env() {  # $1 = host, $2 = lines to set
  printf '%s\n' "$2" | ssh "ubuntu@$1" "set -e; cd /opt/electoraldrift; touch .env; \
    grep -v -E '^(PRIVATE_IP|POSTGRES_PASSWORD|MONGO_PASSWORD|DATABASE_URL|AWS_ACCESS_KEY_ID|AWS_SECRET_ACCESS_KEY|AWS_DEFAULT_REGION|S3_ENDPOINT|LAKE_BUCKET)=' .env > .env.new || true; \
    cat >> .env.new; mv .env.new .env; chmod 600 .env; echo \"\$(hostname): .env updated (\$(wc -l < .env) lines)\""
}

write_env "$APP_IP" "PRIVATE_IP=${APP_PRIV}
MONGO_PASSWORD=${DB_PASS}
${S3_LINES}"

write_env "$DATA_IP" "DATABASE_URL=mongodb://electoraldrift:${DB_PASS}@${APP_PRIV}:27017/electoraldrift?authSource=admin
${S3_LINES}"
