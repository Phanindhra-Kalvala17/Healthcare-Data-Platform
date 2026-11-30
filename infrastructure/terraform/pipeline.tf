# Pipeline: one Lambda function (container image) runs landing -> Bronze -> Silver -> Gold on S3.
# Started by EventBridge on a schedule and whenever a source batch writes its landing/<batch>/_SUCCESS marker.

resource "aws_ecr_repository" "pipeline" {
  name                 = "${local.name}-pipeline"
  image_tag_mutability = "IMMUTABLE"
  image_scanning_configuration {
    scan_on_push = true
  }
  encryption_configuration {
    encryption_type = "KMS"
    kms_key         = aws_kms_key.lake.arn
  }
}

resource "aws_ecr_lifecycle_policy" "pipeline" {
  repository = aws_ecr_repository.pipeline.name
  policy = jsonencode({
    rules = [{
      rulePriority = 1
      description  = "Keep the 10 most recent images"
      selection    = { tagStatus = "any", countType = "imageCountMoreThan", countNumber = 10 }
      action       = { type = "expire" }
    }]
  })
}

# The value is never in Terraform (or its state): add it with `aws secretsmanager put-secret-value` (README).
resource "aws_secretsmanager_secret" "pseudonymization_key" {
  name                    = "${local.name}/pseudonymization-key"
  description             = "HMAC key for Gold-zone patient pseudonyms. Rotating it changes every pseudo_id."
  kms_key_id              = aws_kms_key.lake.arn
  recovery_window_in_days = 30
}

resource "aws_ssm_parameter" "quality_threshold" {
  name  = "/${local.name}/HDP_QUALITY_THRESHOLD"
  type  = "String"
  value = var.quality_threshold
}

resource "aws_cloudwatch_log_group" "pipeline" {
  name              = "/aws/lambda/${local.name}-pipeline"
  retention_in_days = var.log_retention_days
  kms_key_id        = aws_kms_key.lake.arn
}

resource "aws_iam_role" "pipeline" {
  name               = "${local.name}-pipeline"
  assume_role_policy = templatefile("${path.module}/policies/pipeline-trust.json.tftpl", { account_id = local.account_id })
}

resource "aws_iam_role_policy" "pipeline" {
  name = "data-lake-access"
  role = aws_iam_role.pipeline.id
  policy = templatefile("${path.module}/policies/pipeline-data-lake.json.tftpl", {
    bucket_arn  = aws_s3_bucket.lake.arn
    kms_key_arn = aws_kms_key.lake.arn
  })
}

resource "aws_iam_role_policy" "pipeline_runtime" {
  name = "runtime"
  role = aws_iam_role.pipeline.id
  policy = templatefile("${path.module}/policies/pipeline-runtime.json.tftpl", {
    secret_arn    = aws_secretsmanager_secret.pseudonymization_key.arn
    ssm_path_arn  = "arn:aws:ssm:${var.region}:${local.account_id}:parameter/${local.name}"
    topic_arn     = aws_sns_topic.alerts.arn
    log_group_arn = aws_cloudwatch_log_group.pipeline.arn
  })
}

resource "aws_lambda_function" "pipeline" {
  count         = var.pipeline_image == "" ? 0 : 1
  function_name = "${local.name}-pipeline"
  role          = aws_iam_role.pipeline.arn
  package_type  = "Image"
  image_uri     = var.pipeline_image
  architectures = ["x86_64"]
  memory_size   = 2048
  timeout       = 900
  kms_key_arn   = aws_kms_key.lake.arn

  # One run at a time: the Bronze manifest and alerts.jsonl are read-modify-write objects.
  reserved_concurrent_executions = 1

  environment {
    variables = {
      HDP_DATA_DIR                       = "s3://${aws_s3_bucket.lake.bucket}"
      HDP_PSEUDONYMIZATION_KEY_SECRET_ID = aws_secretsmanager_secret.pseudonymization_key.arn
      HDP_SSM_PREFIX                     = "/${local.name}/"
      HDP_ALERT_TOPIC_ARN                = aws_sns_topic.alerts.arn
    }
  }

  logging_config {
    log_format = "Text" # the pipeline already writes one JSON object per line
    log_group  = aws_cloudwatch_log_group.pipeline.name
  }

  depends_on = [aws_iam_role_policy.pipeline, aws_iam_role_policy.pipeline_runtime]
}

resource "aws_lambda_function_event_invoke_config" "pipeline" {
  count                        = length(aws_lambda_function.pipeline)
  function_name                = aws_lambda_function.pipeline[0].function_name
  maximum_retry_attempts       = 1 # the pipeline retries transient I/O itself
  maximum_event_age_in_seconds = 21600
}

resource "aws_cloudwatch_event_rule" "landing_batch" {
  name        = "${local.name}-landing-batch"
  description = "A source batch finished uploading (landing/<batch>/_SUCCESS)"
  event_pattern = jsonencode({
    source        = ["aws.s3"]
    "detail-type" = ["Object Created"]
    detail = {
      bucket = { name = [aws_s3_bucket.lake.bucket] }
      object = { key = [{ wildcard = "landing/*/_SUCCESS" }] }
    }
  })
}

resource "aws_cloudwatch_event_rule" "schedule" {
  name                = "${local.name}-pipeline-schedule"
  schedule_expression = var.schedule_expression
}

locals {
  pipeline_triggers = length(aws_lambda_function.pipeline) == 0 ? {} : {
    landing  = aws_cloudwatch_event_rule.landing_batch
    schedule = aws_cloudwatch_event_rule.schedule
  }
}

resource "aws_cloudwatch_event_target" "pipeline" {
  for_each = local.pipeline_triggers
  rule     = each.value.name
  arn      = aws_lambda_function.pipeline[0].arn
}

resource "aws_lambda_permission" "events" {
  for_each      = local.pipeline_triggers
  statement_id  = "AllowEventBridge-${each.key}"
  action        = "lambda:InvokeFunction"
  function_name = aws_lambda_function.pipeline[0].function_name
  principal     = "events.amazonaws.com"
  source_arn    = each.value.arn
}

output "ecr_repository_url" {
  value = aws_ecr_repository.pipeline.repository_url
}

output "pipeline_function_name" {
  value = one(aws_lambda_function.pipeline[*].function_name)
}

output "pipeline_role_arn" {
  value = aws_iam_role.pipeline.arn
}

output "pseudonymization_secret_id" {
  value = aws_secretsmanager_secret.pseudonymization_key.id
}
