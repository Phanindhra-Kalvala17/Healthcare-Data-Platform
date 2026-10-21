terraform {
  required_version = ">= 1.6"
  required_providers {
    google = {
      source  = "hashicorp/google"
      version = "~> 6.0"
    }
    google-beta = {
      source  = "hashicorp/google-beta"
      version = "~> 6.0"
    }
  }
  # shortcut: local state file; move to a GCS backend before a second person applies
}

provider "google" {
  project = var.project_id
  region  = var.region
  default_labels = {
    project     = "healthcare-data-platform"
    environment = var.environment
    data_class  = "synthetic"
  }
}

# Only for fields the GA provider doesn't have yet: the dashboard's iap_enabled and the IAP service identity.
provider "google-beta" {
  project = var.project_id
  region  = var.region
  default_labels = {
    project     = "healthcare-data-platform"
    environment = var.environment
    data_class  = "synthetic"
  }
}

variable "project_id" {
  type = string
}

variable "region" {
  type = string
}

variable "environment" {
  type = string
}

variable "image" {
  type        = string
  description = "Immutable image tag, e.g. asia-south1-docker.pkg.dev/PROJECT/hdp/hdp:v1"
}

variable "dashboard_users" {
  type        = list(string)
  description = "Who may open the dashboard, e.g. [\"user:you@gmail.com\"]"
  validation {
    condition     = alltrue([for m in var.dashboard_users : can(regex("^(user|group):", m))])
    error_message = "Each entry must start with user: or group: (no public access)."
  }
}

locals {
  name = "hdp-${var.environment}"
  apis = ["run", "artifactregistry", "cloudbuild", "secretmanager", "iap", "cloudkms", "storage"]
}

resource "google_project_service" "apis" {
  for_each           = toset(local.apis)
  service            = "${each.value}.googleapis.com"
  disable_on_destroy = false
}

# --- Encryption key (CMEK) for the data lake ---

resource "google_kms_key_ring" "hdp" {
  name       = local.name
  location   = var.region
  depends_on = [google_project_service.apis]
}

resource "google_kms_crypto_key" "lake" {
  name            = "${local.name}-lake"
  key_ring        = google_kms_key_ring.hdp.id
  rotation_period = "7776000s" # 90 days
}

data "google_storage_project_service_account" "gcs" {
  depends_on = [google_project_service.apis]
}

resource "google_kms_crypto_key_iam_member" "gcs_uses_lake_key" {
  crypto_key_id = google_kms_crypto_key.lake.id
  role          = "roles/cloudkms.cryptoKeyEncrypterDecrypter"
  member        = "serviceAccount:${data.google_storage_project_service_account.gcs.email_address}"
}

# --- Data lake bucket (mounted at /app/data) ---

resource "google_storage_bucket" "lake" {
  name                        = "${var.project_id}-${local.name}-lake"
  location                    = var.region
  uniform_bucket_level_access = true
  public_access_prevention    = "enforced"
  force_destroy               = false
  versioning {
    enabled = true
  }
  encryption {
    default_kms_key_name = google_kms_crypto_key.lake.id
  }
  lifecycle_rule {
    condition {
      days_since_noncurrent_time = 30
    }
    action {
      type = "Delete"
    }
  }
  depends_on = [google_kms_crypto_key_iam_member.gcs_uses_lake_key]
}

# --- Image registry and secret ---

resource "google_artifact_registry_repository" "hdp" {
  repository_id = "hdp"
  location      = var.region
  format        = "DOCKER"
  depends_on    = [google_project_service.apis]
}

# Terraform creates the empty secret only; the value is added with gcloud so it never lands in state.
resource "google_secret_manager_secret" "pseudonymization_key" {
  secret_id = "${local.name}-pseudonymization-key"
  replication {
    auto {}
  }
  depends_on = [google_project_service.apis]
}

# --- Identities: no project-wide roles ---

resource "google_service_account" "pipeline" {
  account_id   = "${local.name}-pipeline"
  display_name = "HDP pipeline job"
}

resource "google_service_account" "dashboard" {
  account_id   = "${local.name}-dashboard"
  display_name = "HDP dashboard (read-only)"
}

resource "google_storage_bucket_iam_member" "pipeline_rw" {
  bucket = google_storage_bucket.lake.name
  role   = "roles/storage.objectUser"
  member = google_service_account.pipeline.member
}

resource "google_storage_bucket_iam_member" "dashboard_ro" {
  bucket = google_storage_bucket.lake.name
  role   = "roles/storage.objectViewer"
  member = google_service_account.dashboard.member
}

resource "google_secret_manager_secret_iam_member" "pipeline_reads_key" {
  secret_id = google_secret_manager_secret.pseudonymization_key.id
  role      = "roles/secretmanager.secretAccessor"
  member    = google_service_account.pipeline.member
}

# --- Pipeline: Cloud Run job, run manually ---

resource "google_cloud_run_v2_job" "pipeline" {
  name     = "${local.name}-pipeline"
  location = var.region
  template {
    task_count = 1
    template {
      service_account = google_service_account.pipeline.email
      max_retries     = 0
      containers {
        image = var.image
        env {
          name = "HDP_PSEUDONYMIZATION_KEY"
          value_source {
            secret_key_ref {
              secret  = google_secret_manager_secret.pseudonymization_key.secret_id
              version = "latest"
            }
          }
        }
        volume_mounts {
          name       = "lake"
          mount_path = "/app/data"
        }
      }
      volumes {
        name = "lake"
        gcs {
          bucket    = google_storage_bucket.lake.name
          read_only = false
        }
      }
    }
  }
  depends_on = [google_storage_bucket_iam_member.pipeline_rw, google_secret_manager_secret_iam_member.pipeline_reads_key]
}

# --- Dashboard: Cloud Run service behind IAP (Google sign-in) ---

resource "google_cloud_run_v2_service" "dashboard" {
  provider     = google-beta
  name         = "${local.name}-dashboard"
  location     = var.region
  launch_stage = "BETA" # iap_enabled is a beta field
  iap_enabled  = true
  ingress      = "INGRESS_TRAFFIC_ALL" # IAP still checks every request
  template {
    service_account       = google_service_account.dashboard.email
    execution_environment = "EXECUTION_ENVIRONMENT_GEN2" # needed for the GCS volume
    scaling {
      max_instance_count = 1
    }
    containers {
      image   = var.image
      command = ["streamlit"]
      args    = ["run", "dashboard/app.py", "--server.address=0.0.0.0", "--server.port=8080"]
      ports {
        container_port = 8080
      }
      volume_mounts {
        name       = "lake"
        mount_path = "/app/data"
      }
    }
    volumes {
      name = "lake"
      gcs {
        bucket    = google_storage_bucket.lake.name
        read_only = true
      }
    }
  }
  depends_on = [google_storage_bucket_iam_member.dashboard_ro]
}

resource "google_project_service_identity" "iap" {
  provider   = google-beta
  service    = "iap.googleapis.com"
  depends_on = [google_project_service.apis]
}

resource "google_cloud_run_v2_service_iam_member" "iap_invokes_dashboard" {
  name     = google_cloud_run_v2_service.dashboard.name
  location = var.region
  role     = "roles/run.invoker"
  member   = "serviceAccount:${google_project_service_identity.iap.email}"
}

resource "google_iap_web_cloud_run_service_iam_member" "dashboard_users" {
  for_each               = toset(var.dashboard_users)
  location               = var.region
  cloud_run_service_name = google_cloud_run_v2_service.dashboard.name
  role                   = "roles/iap.httpsResourceAccessor"
  member                 = each.value
}

# --- Audit trail: log every read/write of lake files and of the key ---

resource "google_project_iam_audit_config" "data_access" {
  for_each = toset(["storage.googleapis.com", "secretmanager.googleapis.com"])
  project  = var.project_id
  service  = each.value
  audit_log_config {
    log_type = "DATA_READ"
  }
  audit_log_config {
    log_type = "DATA_WRITE"
  }
}

output "lake_bucket" {
  value = google_storage_bucket.lake.name
}

output "image_repo" {
  value = "${var.region}-docker.pkg.dev/${var.project_id}/${google_artifact_registry_repository.hdp.repository_id}"
}

output "dashboard_url" {
  value = google_cloud_run_v2_service.dashboard.uri
}
