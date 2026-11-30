variable "region" {
  type = string
}

variable "environment" {
  type = string
}

variable "pipeline_image" {
  type        = string
  default     = ""
  description = "Immutable ECR image URI for the pipeline Lambda, e.g. ACCOUNT.dkr.ecr.ap-south-1.amazonaws.com/hdp-dev-pipeline:v1. Leave empty on the first apply (creates the ECR repo and everything else, but no function)."
}

variable "schedule_expression" {
  type        = string
  default     = "cron(30 1 * * ? *)" # 01:30 UTC = 07:00 IST, daily
  description = "EventBridge schedule for a pipeline run, in addition to runs triggered by landing/*/_SUCCESS markers."
}

variable "quality_threshold" {
  type        = string
  default     = "0.85"
  description = "Stored in SSM Parameter Store as HDP_QUALITY_THRESHOLD; change it there without redeploying."
}

variable "alert_email" {
  type        = string
  default     = ""
  description = "Optional email subscribed to the alert topic (AWS sends a confirmation link)."
}

variable "log_retention_days" {
  type    = number
  default = 30
}

variable "audit_log_retention_days" {
  type        = number
  default     = 2190 # 6 years, the HIPAA documentation retention period
  description = "How long CloudTrail and S3 access logs are kept in the audit bucket."
}

variable "noncurrent_version_days" {
  type        = number
  default     = 90
  description = "How long overwritten or deleted lake objects stay recoverable."
}

variable "athena_bytes_scanned_cutoff" {
  type        = number
  default     = 1073741824 # 1 GiB per query: a cost guard
  description = "Athena cancels any query in the workgroup that would scan more than this."
}
