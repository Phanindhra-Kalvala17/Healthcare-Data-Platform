# Query Gold with Athena: Glue Data Catalog tables over gold/<table>/ and an encrypted, cost-capped workgroup.
# Only Gold (pseudonymized, small cells suppressed) is catalogued. Bronze/Silver hold identifiers and are not.

resource "aws_glue_catalog_database" "gold" {
  name        = replace("${local.name}_gold", "-", "_")
  description = "De-identified Gold zone of the healthcare data platform"
}

locals {
  gold_tables = {
    patient_features = {
      description = "One row per patient, keyed by HMAC pseudonym"
      columns = {
        pseudo_id        = "string"
        sex              = "string"
        age              = "bigint"
        bmi_latest       = "double"
        hba1c_latest     = "double"
        glucose_mean     = "double"
        systolic_bp_mean = "double"
        encounter_count  = "bigint"
        has_diabetes     = "boolean"
      }
    }
    cohort_summary = {
      description = "Counts by age band and sex; cells under 5 are null"
      columns = {
        age_band            = "string"
        sex                 = "string"
        patients            = "bigint"
        diabetes            = "bigint"
        bmi_mean            = "double"
        diabetes_prevalence = "double"
      }
    }
  }
}

resource "aws_glue_catalog_table" "gold" {
  for_each      = local.gold_tables
  name          = each.key
  database_name = aws_glue_catalog_database.gold.name
  description   = each.value.description
  table_type    = "EXTERNAL_TABLE"
  parameters = {
    classification = "parquet"
  }

  storage_descriptor {
    location      = "s3://${aws_s3_bucket.lake.bucket}/gold/${each.key}/"
    input_format  = "org.apache.hadoop.hive.ql.io.parquet.MapredParquetInputFormat"
    output_format = "org.apache.hadoop.hive.ql.io.parquet.MapredParquetOutputFormat"
    ser_de_info {
      serialization_library = "org.apache.hadoop.hive.ql.io.parquet.serde.ParquetHiveSerDe"
    }
    dynamic "columns" {
      for_each = each.value.columns
      content {
        name = columns.key
        type = columns.value
      }
    }
  }
}

resource "aws_athena_workgroup" "gold" {
  name = local.name
  configuration {
    enforce_workgroup_configuration    = true
    publish_cloudwatch_metrics_enabled = true
    bytes_scanned_cutoff_per_query     = var.athena_bytes_scanned_cutoff
    result_configuration {
      output_location = "s3://${aws_s3_bucket.lake.bucket}/athena-results/"
      encryption_configuration {
        encryption_option = "SSE_KMS"
        kms_key_arn       = aws_kms_key.lake.arn
      }
    }
  }
}

# Attach to the people (e.g. an IAM Identity Center permission set) who use the dashboard or query Gold.
resource "aws_iam_policy" "analyst_read" {
  name        = "${local.name}-analyst-read"
  description = "Read Gold, run records and quality reports; query Gold in the ${local.name} Athena workgroup"
  policy = templatefile("${path.module}/policies/analyst-read.json.tftpl", {
    bucket_arn    = aws_s3_bucket.lake.arn
    kms_key_arn   = aws_kms_key.lake.arn
    workgroup_arn = aws_athena_workgroup.gold.arn
    region        = var.region
    account_id    = local.account_id
    glue_database = aws_glue_catalog_database.gold.name
  })
}

output "athena_workgroup" {
  value = aws_athena_workgroup.gold.name
}

output "glue_database" {
  value = aws_glue_catalog_database.gold.name
}

output "analyst_policy_arn" {
  value = aws_iam_policy.analyst_read.arn
}
