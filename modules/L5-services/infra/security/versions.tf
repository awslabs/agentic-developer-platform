terraform {
  # Partial configuration: the reviewed remote state settings are supplied at
  # init time from environments/<env>/modules/l5-security-backend.tfvars so the
  # installed service keeps one shared, locked state instead of local state.
  backend "s3" {}

  required_providers {
    aws = {
      source  = "hashicorp/aws"
      version = "~> 6.0"
    }
  }
}
