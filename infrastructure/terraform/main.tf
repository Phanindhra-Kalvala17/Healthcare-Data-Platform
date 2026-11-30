terraform {
  required_version = ">= 1.10"
  required_providers {
    aws = {
      source  = "hashicorp/aws"
      version = "~> 6.0"
    }
  }
  # shortcut: local state file. Before a second person applies, copy backend.tf.example to backend.tf
  # (S3 backend with native lockfile) and run `terraform init -migrate-state`.
}

provider "aws" {
  region = var.region
  default_tags {
    tags = {
      Project     = "healthcare-data-platform"
      Environment = var.environment
      DataClass   = "synthetic"
    }
  }
}

data "aws_caller_identity" "current" {}

locals {
  name       = "hdp-${var.environment}"
  account_id = data.aws_caller_identity.current.account_id
}

# ---------- Encryption key: lake objects, secret, SNS topic, CloudWatch Logs, Lambda env vars ----------

resource "aws_kms_key" "lake" {
  description             = "${local.name} data lake encryption"
  enable_key_rotation     = true
  deletion_window_in_days = 30
  policy = templatefile("${path.module}/policies/lake-key.json.tftpl", {
    account_id = local.account_id
    region     = var.region
  })
}

resource "aws_kms_alias" "lake" {
  name          = "alias/${local.name}-lake"
  target_key_id = aws_kms_key.lake.key_id
}

# ---------- Data lake bucket: landing/ bronze/ silver/ quarantine/ gold/ reports/ runs/ athena-results/ ----------

resource "aws_s3_bucket" "lake" {
  bucket = "${local.name}-lake-${local.account_id}"
}

resource "aws_s3_bucket_public_access_block" "lake" {
  bucket                  = aws_s3_bucket.lake.id
  block_public_acls       = true
  block_public_policy     = true
  ignore_public_acls      = true
  restrict_public_buckets = true
}

resource "aws_s3_bucket_ownership_controls" "lake" {
  bucket = aws_s3_bucket.lake.id
  rule {
    object_ownership = "BucketOwnerEnforced"
  }
}

resource "aws_s3_bucket_versioning" "lake" {
  bucket = aws_s3_bucket.lake.id
  versioning_configuration {
    status = "Enabled"
  }
}

resource "aws_s3_bucket_server_side_encryption_configuration" "lake" {
  bucket = aws_s3_bucket.lake.id
  rule {
    apply_server_side_encryption_by_default {
      sse_algorithm     = "aws:kms"
      kms_master_key_id = aws_kms_key.lake.arn
    }
    bucket_key_enabled = true
  }
}

resource "aws_s3_bucket_lifecycle_configuration" "lake" {
  bucket = aws_s3_bucket.lake.id

  rule {
    id     = "expire-old-versions"
    status = "Enabled"
    filter {}
    noncurrent_version_expiration {
      noncurrent_days = var.noncurrent_version_days
    }
    abort_incomplete_multipart_upload {
      days_after_initiation = 7
    }
  }

  rule {
    id     = "expire-athena-results"
    status = "Enabled"
    filter {
      prefix = "athena-results/"
    }
    expiration {
      days = 30
    }
  }
}

resource "aws_s3_bucket_logging" "lake" {
  bucket        = aws_s3_bucket.lake.id
  target_bucket = aws_s3_bucket.audit.id
  target_prefix = "s3-access/"
}

# Sends "Object Created" events to EventBridge; the landing rule in pipeline.tf starts the pipeline.
resource "aws_s3_bucket_notification" "lake" {
  bucket      = aws_s3_bucket.lake.id
  eventbridge = true
}

# Policies live as standalone files so IAM Access Analyzer can validate them (scripts/validate_iam_policies.py).
resource "aws_s3_bucket_policy" "lake" {
  bucket     = aws_s3_bucket.lake.id
  policy     = templatefile("${path.module}/policies/lake-bucket.json.tftpl", { bucket_arn = aws_s3_bucket.lake.arn })
  depends_on = [aws_s3_bucket_public_access_block.lake]
}

output "lake_bucket" {
  value = aws_s3_bucket.lake.bucket
}

output "kms_key_arn" {
  value = aws_kms_key.lake.arn
}
