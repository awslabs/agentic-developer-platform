terraform {
  required_version = ">= 1.7, < 2.0"
  required_providers {
    aws        = { source = "hashicorp/aws", version = "~> 6.0" }
    # 3.2.1 repairs all-null identities left by an interrupted first create.
    kubernetes = { source = "hashicorp/kubernetes", version = "~> 3.2.1" }
  }
  backend "s3" {}
}
provider "aws" {
  region              = var.aws_region
  allowed_account_ids = [var.aws_account_id]
}
