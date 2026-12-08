terraform {
  required_version = ">= 1.15.8"

  required_providers {
    google = {
      source  = "hashicorp/google"
      version = ">= 7.0.0, < 8.0.0"
    }
    random = {
      source = "hashicorp/random"
      # version = "1.0.0"
    }
  }
}

module "lb" {
  source  = "GoogleCloudPlatform/lb-http/google"
  version = "~> 14.0"
}

resource "google_cloudfunctions_function" "fn" {
  runtime = "python312"
}

resource "google_redis_instance" "cache" {
  redis_version = "REDIS_7_0"
}
