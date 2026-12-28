#!/bin/bash
# No 'set -e' here so it continues clearing resources even if one step fails

REGION="us-east-1"

echo "🔍 Finding active Resy runner instances..."
INSTANCE_IDS=$(aws ec2 describe-instances \
  --filters "Name=tag:Name,Values=resy-runner" "Name=instance-state-name,Values=running,stopped,pending" \
  --region $REGION \
  --query "Reservations[*].Instances[*].InstanceId" --output text)

if [ -z "$INSTANCE_IDS" ]; then
    echo "No active instances found."
else
    echo "Terminating instances: $INSTANCE_IDS"
    aws ec2 terminate-instances --instance-ids $INSTANCE_IDS --region $REGION > /dev/null
    echo "Waiting for termination to complete..."
    aws ec2 wait instance-terminated --instance-ids $INSTANCE_IDS --region $REGION
    echo "Instances terminated."
fi

echo "🗑️ Clearing EC2-only tokens from SSM Parameter Store..."
# /resy/api_key, /resy/email, /resy/password and /resy/auth_token are left alone: the
# scheduled resy-booker Lambda (aws/deploy.sh) reads them before every drop.
aws ssm delete-parameter --name "/resy/payment_method_id" --region $REGION 2>/dev/null || true

echo "Teardown complete."