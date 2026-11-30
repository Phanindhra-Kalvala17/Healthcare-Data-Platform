# Alerts (SNS + CloudWatch alarm) and audit trail (CloudTrail + S3 access logs in a separate audit bucket).

resource "aws_sns_topic" "alerts" {
  name              = "${local.name}-alerts"
  kms_master_key_id = aws_kms_key.lake.arn
}

resource "aws_sns_topic_subscription" "alert_email" {
  count     = var.alert_email == "" ? 0 : 1
  topic_arn = aws_sns_topic.alerts.arn
  protocol  = "email"
  endpoint  = var.alert_email
}

# The pipeline publishes its own alerts (quality breaches, failed runs). This alarm also catches crashes,
# timeouts and out-of-memory errors that end the function before it can publish.
resource "aws_cloudwatch_metric_alarm" "pipeline_errors" {
  count               = length(aws_lambda_function.pipeline)
  alarm_name          = "${local.name}-pipeline-errors"
  namespace           = "AWS/Lambda"
  metric_name         = "Errors"
  dimensions          = { FunctionName = aws_lambda_function.pipeline[0].function_name }
  statistic           = "Sum"
  period              = 300
  evaluation_periods  = 1
  comparison_operator = "GreaterThanOrEqualToThreshold"
  threshold           = 1
  treat_missing_data  = "notBreaching"
  alarm_actions       = [aws_sns_topic.alerts.arn]
}

# S3 server access logs can't be written to an SSE-KMS bucket, so the audit bucket uses SSE-S3.
resource "aws_s3_bucket" "audit" {
  bucket = "${local.name}-audit-${local.account_id}"
}

resource "aws_s3_bucket_public_access_block" "audit" {
  bucket                  = aws_s3_bucket.audit.id
  block_public_acls       = true
  block_public_policy     = true
  ignore_public_acls      = true
  restrict_public_buckets = true
}

resource "aws_s3_bucket_ownership_controls" "audit" {
  bucket = aws_s3_bucket.audit.id
  rule {
    object_ownership = "BucketOwnerEnforced"
  }
}

resource "aws_s3_bucket_versioning" "audit" {
  bucket = aws_s3_bucket.audit.id
  versioning_configuration {
    status = "Enabled"
  }
}

resource "aws_s3_bucket_server_side_encryption_configuration" "audit" {
  bucket = aws_s3_bucket.audit.id
  rule {
    apply_server_side_encryption_by_default {
      sse_algorithm = "AES256"
    }
  }
}

resource "aws_s3_bucket_lifecycle_configuration" "audit" {
  bucket = aws_s3_bucket.audit.id
  rule {
    id     = "retain-audit-logs"
    status = "Enabled"
    filter {}
    transition {
      days          = 90
      storage_class = "GLACIER_IR"
    }
    expiration {
      days = var.audit_log_retention_days
    }
    noncurrent_version_expiration {
      noncurrent_days = 30
    }
  }
}

locals {
  trail_name = "${local.name}-audit"
}

resource "aws_s3_bucket_policy" "audit" {
  bucket = aws_s3_bucket.audit.id
  policy = templatefile("${path.module}/policies/audit-bucket.json.tftpl", {
    audit_bucket_arn = aws_s3_bucket.audit.arn
    lake_bucket_arn  = aws_s3_bucket.lake.arn
    account_id       = local.account_id
    trail_arn        = "arn:aws:cloudtrail:${var.region}:${local.account_id}:trail/${local.trail_name}"
  })
  depends_on = [aws_s3_bucket_public_access_block.audit]
}

# Who read or changed which lake object, and every management API call (IAM, KMS, Lambda, ...).
resource "aws_cloudtrail" "audit" {
  name                          = local.trail_name
  s3_bucket_name                = aws_s3_bucket.audit.id
  s3_key_prefix                 = "cloudtrail"
  is_multi_region_trail         = true
  include_global_service_events = true
  enable_log_file_validation    = true

  event_selector {
    read_write_type           = "All"
    include_management_events = true
    data_resource {
      type   = "AWS::S3::Object"
      values = ["${aws_s3_bucket.lake.arn}/"]
    }
  }

  depends_on = [aws_s3_bucket_policy.audit]
}

output "alert_topic_arn" {
  value = aws_sns_topic.alerts.arn
}

output "audit_bucket" {
  value = aws_s3_bucket.audit.bucket
}
