terraform {
  required_version = ">= 1.5"

  required_providers {
    google = {
      source  = "hashicorp/google"
      version = "~> 6.0"
    }
  }

  # Remote state lives in the GCS bucket created by state_bucket.tf.
  #
  # The bucket doesn't exist on the first run, so bootstrap uses a temporary
  # local backend via backend_override.tf. See "First-time bootstrap" in
  # README.md (`init -backend=false` alone does NOT work).
  #
  # After that, `terraform init -backend-config=backend.hcl` / `plan` /
  # `apply` use the bucket.
  backend "gcs" {}
}
