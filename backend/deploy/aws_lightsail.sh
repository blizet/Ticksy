#!/usr/bin/env bash
# Build the API image, push it to ECR and roll it out on the Lightsail container service.
#
#   bash deploy/aws_lightsail.sh            # from backend/, with backend/.env filled in
#
# First run creates: ECR repo `conduence-api`, Lightsail container service `conduence-api`
# (micro, 1 node: the watcher and publisher must run exactly once) with private ECR pull
# access. Later runs only build, push and deploy a new revision.
# The container's environment is backend/.env; values are never printed.
set -euo pipefail

SERVICE=${SERVICE:-conduence-api}
REPO_NAME=${REPO_NAME:-conduence-api}
POWER=${POWER:-micro}
REGION=${AWS_REGION:-$(aws configure get region || echo us-east-1)}
TAG=$(date -u +%Y%m%d-%H%M%S)
TMP=$(mktemp -d)
trap 'rm -rf "$TMP"' EXIT

cd "$(dirname "$0")/.."
[ -f .env ] || { echo "backend/.env is missing"; exit 1; }

repo=$(aws ecr describe-repositories --region "$REGION" --repository-names "$REPO_NAME" \
         --query 'repositories[0].repositoryUri' --output text 2>/dev/null) ||
repo=$(aws ecr create-repository --region "$REGION" --repository-name "$REPO_NAME" \
         --image-scanning-configuration scanOnPush=true --query 'repository.repositoryUri' --output text)

docker build -t "$REPO_NAME:$TAG" .
aws ecr get-login-password --region "$REGION" | docker login --username AWS --password-stdin "${repo%%/*}"
docker tag "$REPO_NAME:$TAG" "$repo:$TAG"
docker push "$repo:$TAG"

if ! aws lightsail get-container-services --region "$REGION" --service-name "$SERVICE" >/dev/null 2>&1; then
  aws lightsail create-container-service --region "$REGION" --service-name "$SERVICE" --power "$POWER" --scale 1 \
    --private-registry-access 'ecrImagePullerRole={isActive=true}' >/dev/null
fi
until [ "$(aws lightsail get-container-services --region "$REGION" --service-name "$SERVICE" \
            --query 'containerServices[0].state' --output text)" != "PENDING" ]; do sleep 15; done

puller=$(aws lightsail get-container-services --region "$REGION" --service-name "$SERVICE" \
           --query 'containerServices[0].privateRegistryAccess.ecrImagePullerRole.principalArn' --output text)
cat > "$TMP/policy.json" <<EOF
{"Version":"2012-10-17","Statement":[{"Sid":"LightsailPull","Effect":"Allow","Principal":{"AWS":"$puller"},"Action":["ecr:BatchGetImage","ecr:GetDownloadUrlForLayer"]}]}
EOF
aws ecr set-repository-policy --region "$REGION" --repository-name "$REPO_NAME" --policy-text "file://$TMP/policy.json" >/dev/null

python - "$repo:$TAG" "$TMP/deploy.json" <<'EOF'
import json, sys
from dotenv import dotenv_values
env = {k: v for k, v in dotenv_values(".env").items() if v}
env["PORT"] = "8080"
json.dump({
    "containers": {"api": {"image": sys.argv[1], "environment": env, "ports": {"8080": "HTTP"}}},
    "publicEndpoint": {"containerName": "api", "containerPort": 8080,
                       "healthCheck": {"path": "/api/health", "intervalSeconds": 10, "timeoutSeconds": 5,
                                       "healthyThreshold": 2, "unhealthyThreshold": 3, "successCodes": "200"}},
}, open(sys.argv[2], "w"))
EOF
aws lightsail create-container-service-deployment --region "$REGION" --service-name "$SERVICE" \
  --cli-input-json "file://$TMP/deploy.json" >/dev/null

echo "Deploying $repo:$TAG ..."
while :; do
  state=$(aws lightsail get-container-services --region "$REGION" --service-name "$SERVICE"             --query 'containerServices[0].[currentDeployment.state, nextDeployment.state]' --output text)
  case "$state" in
    *FAILED*) echo "Deployment failed: $state (see the service's logs in the Lightsail console)"; exit 1 ;;
    ACTIVE*None) break ;;
  esac
  sleep 15
done
url=$(aws lightsail get-container-services --region "$REGION" --service-name "$SERVICE" \
        --query 'containerServices[0].url' --output text)
echo "Live: ${url%/}   (conduence --api ${url%/})"
curl -s "${url%/}/api/health"; echo
