# Local state and plan-only tests: real provider schemas, fake credentials, no
# discovery/authentication, no refresh, and only unreachable loopback endpoints.
terraform {
  required_providers {
    aws = {
      source  = "hashicorp/aws"
      version = "~> 6.0"
    }
    kubernetes = {
      source  = "hashicorp/kubernetes"
      version = "~> 2.23"
    }
  }
}

provider "aws" {
  region                      = "us-east-1"
  access_key                  = "testing"
  secret_key                  = "testing"
  skip_credentials_validation = true
  skip_metadata_api_check     = true
  skip_requesting_account_id  = true
  endpoints {
    dynamodb = "http://127.0.0.1:1"
    sts      = "http://127.0.0.1:1"
  }
}

provider "kubernetes" {
  host  = "http://127.0.0.1:1"
  token = "testing"
}
