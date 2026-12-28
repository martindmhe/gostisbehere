#!/bin/bash
# Deploy (or update) the serverless scheduler. Safe to re-run after any code change.
#
#   ./aws/deploy.sh
#
# Creates/updates, in us-east-1:
#   SSM      /resy/api_key, /resy/email, /resy/password   (SecureString, from .env)
#            /resy/auth_token is pushed by `manage.py login --push-aws`, not here
#   DynamoDB resy-plans                                    (one row per plan)
#   SNS      resy-notify + email subscription              (NOTIFY_EMAIL, else RESY_EMAIL)
#   IAM      ResyLambdaRole, ResySchedulerRole
#   Lambda   resy-booker                                   (python3.13, 15 min timeout)
#   Scheduler group "resy" + daily health check at 09:00 America/New_York
set -euo pipefail

REGION="us-east-1"
FN="resy-booker"
TABLE="resy-plans"
TOPIC="resy-notify"
GROUP="resy"
LAMBDA_ROLE="ResyLambdaRole"
SCHED_ROLE="ResySchedulerRole"

HERE="$(cd "$(dirname "$0")" && pwd)"
ROOT="$(dirname "$HERE")"
BUILD="$ROOT/build/lambda"
ZIP="$ROOT/build/resy-booker.zip"
ENV_FILE="$ROOT/.env"

ACCOUNT=$(aws sts get-caller-identity --query Account --output text)
FN_ARN="arn:aws:lambda:$REGION:$ACCOUNT:function:$FN"
SCHED_ROLE_ARN="arn:aws:iam::$ACCOUNT:role/$SCHED_ROLE"
LAMBDA_ROLE_ARN="arn:aws:iam::$ACCOUNT:role/$LAMBDA_ROLE"
TABLE_ARN="arn:aws:dynamodb:$REGION:$ACCOUNT:table/$TABLE"

envval() {  # read one key from .env with python-dotenv (handles quoting, '!', bad lines)
  python3 - "$ENV_FILE" "$1" 2>/dev/null <<'PY'
import sys
from dotenv import dotenv_values
print(dotenv_values(sys.argv[1]).get(sys.argv[2]) or "")
PY
}

echo "1/7 secrets -> SSM"
python3 - "$ENV_FILE" "$REGION" 2>/dev/null <<'PY'
import sys
import boto3
from dotenv import dotenv_values
env = dotenv_values(sys.argv[1])
ssm = boto3.client("ssm", region_name=sys.argv[2])
for key, name in (("RESY_API_KEY", "api_key"), ("RESY_EMAIL", "email"), ("RESY_PASSWORD", "password")):
    value = env.get(key)
    if not value:
        sys.exit(f"  {key} is missing from .env")
    ssm.put_parameter(Name=f"/resy/{name}", Value=value, Type="SecureString", Overwrite=True)
    print(f"  /resy/{name} set")
PY

echo "2/7 DynamoDB table $TABLE"
if ! aws dynamodb describe-table --table-name "$TABLE" --region "$REGION" >/dev/null 2>&1; then
  aws dynamodb create-table --table-name "$TABLE" --region "$REGION" \
    --attribute-definitions AttributeName=plan_id,AttributeType=S \
    --key-schema AttributeName=plan_id,KeyType=HASH \
    --billing-mode PAY_PER_REQUEST >/dev/null
  aws dynamodb wait table-exists --table-name "$TABLE" --region "$REGION"
  echo "  created"
else
  echo "  exists"
fi

echo "3/7 SNS topic $TOPIC"
TOPIC_ARN=$(aws sns create-topic --name "$TOPIC" --region "$REGION" --query TopicArn --output text)
NOTIFY_EMAIL="$(envval NOTIFY_EMAIL)"
[ -z "$NOTIFY_EMAIL" ] && NOTIFY_EMAIL="$(envval RESY_EMAIL)"
if aws sns list-subscriptions-by-topic --topic-arn "$TOPIC_ARN" --region "$REGION" \
     --query "Subscriptions[?Endpoint=='$NOTIFY_EMAIL'].SubscriptionArn" --output text | grep -q .; then
  echo "  $NOTIFY_EMAIL already subscribed"
else
  aws sns subscribe --topic-arn "$TOPIC_ARN" --region "$REGION" \
    --protocol email --notification-endpoint "$NOTIFY_EMAIL" >/dev/null
  echo "  subscribed $NOTIFY_EMAIL — CLICK THE CONFIRMATION LINK in that inbox"
fi

echo "4/7 IAM roles"
if ! aws iam get-role --role-name "$LAMBDA_ROLE" >/dev/null 2>&1; then
  aws iam create-role --role-name "$LAMBDA_ROLE" --assume-role-policy-document \
    '{"Version":"2012-10-17","Statement":[{"Effect":"Allow","Principal":{"Service":"lambda.amazonaws.com"},"Action":"sts:AssumeRole"}]}' >/dev/null
  echo "  created $LAMBDA_ROLE"
fi
aws iam attach-role-policy --role-name "$LAMBDA_ROLE" \
  --policy-arn arn:aws:iam::aws:policy/service-role/AWSLambdaBasicExecutionRole
aws iam put-role-policy --role-name "$LAMBDA_ROLE" --policy-name resy-booker --policy-document "$(cat <<JSON
{"Version":"2012-10-17","Statement":[
  {"Effect":"Allow","Action":"ssm:GetParameters","Resource":"arn:aws:ssm:$REGION:$ACCOUNT:parameter/resy/*"},
  {"Effect":"Allow","Action":"ssm:PutParameter","Resource":"arn:aws:ssm:$REGION:$ACCOUNT:parameter/resy/auth_token"},
  {"Effect":"Allow","Action":"kms:Decrypt","Resource":"*","Condition":{"StringEquals":{"kms:ViaService":"ssm.$REGION.amazonaws.com"}}},
  {"Effect":"Allow","Action":["dynamodb:GetItem","dynamodb:PutItem","dynamodb:UpdateItem","dynamodb:Scan"],"Resource":"$TABLE_ARN"},
  {"Effect":"Allow","Action":"sns:Publish","Resource":"$TOPIC_ARN"},
  {"Effect":"Allow","Action":"scheduler:GetSchedule","Resource":"arn:aws:scheduler:$REGION:$ACCOUNT:schedule/$GROUP/*"}
]}
JSON
)"
if ! aws iam get-role --role-name "$SCHED_ROLE" >/dev/null 2>&1; then
  aws iam create-role --role-name "$SCHED_ROLE" --assume-role-policy-document "$(cat <<JSON
{"Version":"2012-10-17","Statement":[{"Effect":"Allow","Principal":{"Service":"scheduler.amazonaws.com"},"Action":"sts:AssumeRole","Condition":{"StringEquals":{"aws:SourceAccount":"$ACCOUNT"}}}]}
JSON
)" >/dev/null
  echo "  created $SCHED_ROLE"
fi
aws iam put-role-policy --role-name "$SCHED_ROLE" --policy-name invoke-resy-booker --policy-document \
  "{\"Version\":\"2012-10-17\",\"Statement\":[{\"Effect\":\"Allow\",\"Action\":\"lambda:InvokeFunction\",\"Resource\":[\"$FN_ARN\",\"$FN_ARN:*\"]}]}"
echo "  policies up to date"

echo "5/7 package"
rm -rf "$BUILD" "$ZIP"
mkdir -p "$BUILD"
python3 -m pip install -q --disable-pip-version-check --target "$BUILD" \
  --platform manylinux2014_x86_64 --implementation cp --python-version 3.13 --only-binary=:all: \
  "httpx[http2]>=0.27" python-dotenv
for f in api_log auth cli client clock config errors lambda_handler resy_booker slots store; do
  cp "$ROOT/$f.py" "$BUILD/"
done
(cd "$BUILD" && zip -qr "$ZIP" .)
echo "  $(du -h "$ZIP" | cut -f1) zip"

echo "6/7 Lambda $FN"
ENV_JSON="{\"Variables\":{\"RESY_LOGS_DIR\":\"/tmp/logs\",\"RESY_NOTIFY_TOPIC_ARN\":\"$TOPIC_ARN\",\"RESY_PLANS_TABLE\":\"$TABLE\"}}"
if aws lambda get-function --function-name "$FN" --region "$REGION" >/dev/null 2>&1; then
  aws lambda update-function-code --function-name "$FN" --region "$REGION" --zip-file "fileb://$ZIP" >/dev/null
  aws lambda wait function-updated --function-name "$FN" --region "$REGION"
  aws lambda update-function-configuration --function-name "$FN" --region "$REGION" \
    --runtime python3.13 --handler lambda_handler.handler --timeout 900 --memory-size 512 \
    --role "$LAMBDA_ROLE_ARN" --environment "$ENV_JSON" >/dev/null
  aws lambda wait function-updated --function-name "$FN" --region "$REGION"
  echo "  updated"
else
  # A just-created role takes a few seconds to become assumable by Lambda.
  for attempt in 1 2 3 4 5 6 7 8 9 10; do
    if aws lambda create-function --function-name "$FN" --region "$REGION" \
         --runtime python3.13 --handler lambda_handler.handler --timeout 900 --memory-size 512 \
         --role "$LAMBDA_ROLE_ARN" --environment "$ENV_JSON" --zip-file "fileb://$ZIP" >/dev/null 2>&1; then
      break
    fi
    [ "$attempt" = 10 ] && { echo "  create-function kept failing"; exit 1; }
    sleep 6
  done
  aws lambda wait function-active-v2 --function-name "$FN" --region "$REGION"
  echo "  created"
fi
# Never auto-retry a booking run (a retry after a partial success could double-book).
aws lambda put-function-event-invoke-config --function-name "$FN" --region "$REGION" \
  --maximum-retry-attempts 0 --maximum-event-age-in-seconds 3600 >/dev/null

echo "7/7 scheduler group + daily health check"
aws scheduler create-schedule-group --name "$GROUP" --region "$REGION" >/dev/null 2>&1 || true
HEALTH_TARGET="{\"Arn\":\"$FN_ARN\",\"RoleArn\":\"$SCHED_ROLE_ARN\",\"Input\":\"{\\\"action\\\":\\\"health\\\"}\",\"RetryPolicy\":{\"MaximumRetryAttempts\":2}}"
if aws scheduler get-schedule --name health --group-name "$GROUP" --region "$REGION" >/dev/null 2>&1; then
  VERB=update-schedule
else
  VERB=create-schedule
fi
for attempt in 1 2 3 4 5 6 7 8 9 10; do
  if aws scheduler "$VERB" --name health --group-name "$GROUP" --region "$REGION" \
       --schedule-expression "cron(0 9 * * ? *)" --schedule-expression-timezone America/New_York \
       --flexible-time-window Mode=OFF --target "$HEALTH_TARGET" >/dev/null 2>&1; then
    break
  fi
  [ "$attempt" = 10 ] && { echo "  $VERB kept failing"; exit 1; }
  sleep 6
done
echo "  health check: daily 09:00 America/New_York"

echo
echo "Deployed. Next: python3 manage.py plan add --publish   (or: plan publish <file>)"
