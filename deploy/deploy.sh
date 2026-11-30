#!/usr/bin/env bash
# End-to-end deploy: ECR repo -> IAM execution role -> build/push ARM64 image
# -> create or update the AgentCore Runtime -> the software factory stack
# (deploy/factory.yaml: DynamoDB, SQS, Lambdas, API Gateway, alarms) -> wait
# for the runtime to be READY.
#
# Requires: aws cli (configured), docker with buildx, python3 + boto3.
# Set FACTORY=0 to deploy only the interactive agent, without the factory.
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PROJECT_ROOT="$(dirname "$SCRIPT_DIR")"

# The desktop app's setup wizard passes everything in the environment and sets
# CLOUDAGENT_SKIP_DOTENV so a developer's .env can't override the chosen account.
if [ -f "$PROJECT_ROOT/.env" ] && [ -z "${CLOUDAGENT_SKIP_DOTENV:-}" ]; then
  set -a
  # shellcheck disable=SC1091
  source "$PROJECT_ROOT/.env"
  set +a
fi

: "${AWS_REGION:?set AWS_REGION in .env or the environment}"
# create_runtime.py needs boto3: prefer the project's venv over the system python.
PYTHON="${PYTHON:-python3}"
[ -x "$PROJECT_ROOT/.venv/bin/python" ] && PYTHON="$PROJECT_ROOT/.venv/bin/python"
ECR_REPOSITORY="${ECR_REPOSITORY:-cloudagent}"
AGENT_RUNTIME_NAME="${AGENT_RUNTIME_NAME:-cloudagent}"
IAM_ROLE_NAME="${IAM_ROLE_NAME:-CloudAgentRuntimeRole}"
GITHUB_TOKEN_SECRET_ID="${GITHUB_TOKEN_SECRET_ID:-cloudagent/github-token}"

FACTORY="${FACTORY:-1}"
FACTORY_STACK="${FACTORY_STACK:-cloudagent-factory}"
FACTORY_TABLE="${FACTORY_TABLE:-cloudagent-factory}"

ACCOUNT_ID="$(aws sts get-caller-identity --query Account --output text)"
# Bucket names are global, so the account and region make these unique.
FACTORY_BUCKET="${FACTORY_BUCKET:-cloudagent-factory-${ACCOUNT_ID}-${AWS_REGION}}"
DEPLOY_BUCKET="${DEPLOY_BUCKET:-cloudagent-deploy-${ACCOUNT_ID}-${AWS_REGION}}"
ECR_URI="${ACCOUNT_ID}.dkr.ecr.${AWS_REGION}.amazonaws.com/${ECR_REPOSITORY}"

echo "==> Account: $ACCOUNT_ID   Region: $AWS_REGION"

echo "==> Ensuring ECR repository '$ECR_REPOSITORY'"
aws ecr describe-repositories --repository-names "$ECR_REPOSITORY" --region "$AWS_REGION" >/dev/null 2>&1 \
  || aws ecr create-repository --repository-name "$ECR_REPOSITORY" --region "$AWS_REGION" >/dev/null

echo "==> Logging in to ECR"
aws ecr get-login-password --region "$AWS_REGION" \
  | docker login --username AWS --password-stdin "${ACCOUNT_ID}.dkr.ecr.${AWS_REGION}.amazonaws.com"

echo "==> Ensuring IAM execution role '$IAM_ROLE_NAME'"
TRUST_POLICY=$(cat <<JSON
{
  "Version": "2012-10-17",
  "Statement": [{
    "Effect": "Allow",
    "Principal": {"Service": "bedrock-agentcore.amazonaws.com"},
    "Action": "sts:AssumeRole",
    "Condition": {"StringEquals": {"aws:SourceAccount": "${ACCOUNT_ID}"}}
  }]
}
JSON
)

# The bucket is write-only for the sandbox: run artifacts under runs/, dependency cache archives under
# deps/ (large, so uploaded in parts; a failed upload may abort its own). No s3:Get* or s3:List* here,
# ever: every project's sandbox has this one role, and none may read another's runs or packages. What
# a sandbox needs back, the dispatcher Lambda signs a link for (deploy/factory.yaml).
PERMISSION_POLICY=$(cat <<JSON
{
  "Version": "2012-10-17",
  "Statement": [
    {
      "Sid": "BedrockModelAccess",
      "Effect": "Allow",
      "Action": ["bedrock:InvokeModel", "bedrock:InvokeModelWithResponseStream"],
      "Resource": "*"
    },
    {
      "Sid": "ECRAuth",
      "Effect": "Allow",
      "Action": "ecr:GetAuthorizationToken",
      "Resource": "*"
    },
    {
      "Sid": "ECRPull",
      "Effect": "Allow",
      "Action": ["ecr:BatchGetImage", "ecr:GetDownloadUrlForLayer"],
      "Resource": "arn:aws:ecr:${AWS_REGION}:${ACCOUNT_ID}:repository/${ECR_REPOSITORY}"
    },
    {
      "Sid": "Logs",
      "Effect": "Allow",
      "Action": ["logs:CreateLogGroup", "logs:CreateLogStream", "logs:PutLogEvents", "logs:DescribeLogStreams"],
      "Resource": "arn:aws:logs:${AWS_REGION}:${ACCOUNT_ID}:log-group:/aws/bedrock-agentcore/*"
    },
    {
      "Sid": "Tracing",
      "Effect": "Allow",
      "Action": ["xray:PutTraceSegments", "xray:PutTelemetryRecords", "cloudwatch:PutMetricData"],
      "Resource": "*"
    },
    {
      "Sid": "GitHubSecret",
      "Effect": "Allow",
      "Action": "secretsmanager:GetSecretValue",
      "Resource": [
        "arn:aws:secretsmanager:${AWS_REGION}:${ACCOUNT_ID}:secret:${GITHUB_TOKEN_SECRET_ID}*",
        "arn:aws:secretsmanager:${AWS_REGION}:${ACCOUNT_ID}:secret:cloudagent/trackers/*"
      ]
    },
    {
      "Sid": "FactoryState",
      "Effect": "Allow",
      "Action": ["dynamodb:GetItem", "dynamodb:PutItem", "dynamodb:UpdateItem", "dynamodb:DeleteItem", "dynamodb:Query"],
      "Resource": [
        "arn:aws:dynamodb:${AWS_REGION}:${ACCOUNT_ID}:table/${FACTORY_TABLE}",
        "arn:aws:dynamodb:${AWS_REGION}:${ACCOUNT_ID}:table/${FACTORY_TABLE}/index/*"
      ]
    },
    {
      "Sid": "FactoryArtifacts",
      "Effect": "Allow",
      "Action": "s3:PutObject",
      "Resource": [
        "arn:aws:s3:::${FACTORY_BUCKET}/runs/*",
        "arn:aws:s3:::${FACTORY_BUCKET}/deps/*"
      ]
    },
    {
      "Sid": "DependencyCacheUploadCleanup",
      "Effect": "Allow",
      "Action": "s3:AbortMultipartUpload",
      "Resource": "arn:aws:s3:::${FACTORY_BUCKET}/deps/*"
    }
  ]
}
JSON
)

if aws iam get-role --role-name "$IAM_ROLE_NAME" >/dev/null 2>&1; then
  aws iam update-assume-role-policy --role-name "$IAM_ROLE_NAME" --policy-document "$TRUST_POLICY"
else
  aws iam create-role --role-name "$IAM_ROLE_NAME" --assume-role-policy-document "$TRUST_POLICY" >/dev/null
fi
aws iam put-role-policy --role-name "$IAM_ROLE_NAME" --policy-name "CloudAgentRuntimePermissions" --policy-document "$PERMISSION_POLICY"
ROLE_ARN="arn:aws:iam::${ACCOUNT_ID}:role/${IAM_ROLE_NAME}"
echo "==> Role ready: $ROLE_ARN"
echo "    (waiting a few seconds for IAM propagation)"
sleep 10

echo "==> Building and pushing ARM64 image"
docker buildx inspect cloudagent-builder >/dev/null 2>&1 || docker buildx create --name cloudagent-builder --use
docker buildx build --builder cloudagent-builder --platform linux/arm64 \
  -t "${ECR_URI}:latest" -f "$PROJECT_ROOT/Dockerfile" "$PROJECT_ROOT" --push

echo "==> Creating/updating AgentCore Runtime"
RUNTIME_OUTPUT="$(mktemp)"
trap 'rm -f "$RUNTIME_OUTPUT"' EXIT
AWS_REGION="$AWS_REGION" \
FACTORY_TABLE="$FACTORY_TABLE" \
FACTORY_BUCKET="$FACTORY_BUCKET" \
AGENT_RUNTIME_NAME="$AGENT_RUNTIME_NAME" \
CONTAINER_URI="${ECR_URI}:latest" \
FACTORY_IMAGE_ID="$(date -u +%Y%m%dT%H%M%SZ)" \
ROLE_ARN="$ROLE_ARN" \
GITHUB_TOKEN_SECRET_ID="$GITHUB_TOKEN_SECRET_ID" \
BEDROCK_MODEL_ID="${BEDROCK_MODEL_ID:-}" \
GIT_AUTHOR_NAME="${GIT_AUTHOR_NAME:-}" \
GIT_AUTHOR_EMAIL="${GIT_AUTHOR_EMAIL:-}" \
IDLE_TIMEOUT_SECONDS="${IDLE_TIMEOUT_SECONDS:-900}" \
MAX_LIFETIME_SECONDS="${MAX_LIFETIME_SECONDS:-28800}" \
PLATFORM_VERSION="${PLATFORM_VERSION:-V2}" \
  "$PYTHON" "$SCRIPT_DIR/create_runtime.py" | tee "$RUNTIME_OUTPUT"
RUNTIME_ARN="$(sed -n 's/^agentRuntimeArn: //p' "$RUNTIME_OUTPUT")"

# create_runtime.py only submits the change. AgentCore rolls the image out afterwards, so the
# deploy isn't done until the runtime is READY; a rollout that fails stops it here.
wait_for_runtime() {
  echo "==> Waiting for the agent runtime to be ready"
  AWS_REGION="$AWS_REGION" "$PYTHON" "$SCRIPT_DIR/wait_runtime.py" "$RUNTIME_ARN"
}

if [ "$FACTORY" = "0" ]; then
  echo "==> FACTORY=0: skipping the software factory stack"
  wait_for_runtime
  exit 0
fi
: "${RUNTIME_ARN:?could not read the runtime ARN from create_runtime.py}"

echo "==> Packaging the factory Lambdas"
BUILD_DIR="$PROJECT_ROOT/build"
rm -rf "$BUILD_DIR/lambda"
mkdir -p "$BUILD_DIR/lambda"
# The Lambdas run factory/ on the stock Python runtime: it needs only boto3.
tar -C "$PROJECT_ROOT" --exclude='__pycache__' -cf - factory | tar -C "$BUILD_DIR/lambda" -xf -

if ! aws s3api head-bucket --bucket "$DEPLOY_BUCKET" 2>/dev/null; then
  echo "==> Creating deployment bucket '$DEPLOY_BUCKET'"
  if [ "$AWS_REGION" = "us-east-1" ]; then
    aws s3api create-bucket --bucket "$DEPLOY_BUCKET" --region "$AWS_REGION" >/dev/null
  else
    aws s3api create-bucket --bucket "$DEPLOY_BUCKET" --region "$AWS_REGION" \
      --create-bucket-configuration "LocationConstraint=$AWS_REGION" >/dev/null
  fi
  aws s3api put-public-access-block --bucket "$DEPLOY_BUCKET" --public-access-block-configuration \
    BlockPublicAcls=true,IgnorePublicAcls=true,BlockPublicPolicy=true,RestrictPublicBuckets=true
fi

echo "==> Deploying the factory stack '$FACTORY_STACK'"
aws cloudformation package --region "$AWS_REGION" \
  --template-file "$SCRIPT_DIR/factory.yaml" --s3-bucket "$DEPLOY_BUCKET" --s3-prefix factory \
  --output-template-file "$BUILD_DIR/factory.packaged.yaml" >/dev/null
aws cloudformation deploy --region "$AWS_REGION" --stack-name "$FACTORY_STACK" \
  --template-file "$BUILD_DIR/factory.packaged.yaml" --capabilities CAPABILITY_IAM --no-fail-on-empty-changeset \
  --parameter-overrides \
    "TableName=$FACTORY_TABLE" "BucketName=$FACTORY_BUCKET" "RuntimeArn=$RUNTIME_ARN" \
    "GitHubTokenSecretId=$GITHUB_TOKEN_SECRET_ID" "AlarmEmail=${FACTORY_ALARM_EMAIL:-}"

# Last: the rollout has had the stack deploy's time to get on with it.
wait_for_runtime

echo "==> Factory ready"
aws cloudformation describe-stacks --region "$AWS_REGION" --stack-name "$FACTORY_STACK" \
  --query 'Stacks[0].Outputs[].[OutputKey,OutputValue]' --output text
echo
echo "Next: connect a repo's backlog with"
echo "  cloudagent factory project add <name> --repo https://github.com/<org>/<repo>"
