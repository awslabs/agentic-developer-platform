# The backend remains private under S3 Block Public Access. Optional workspace
# access binds an exact trusted role to an exact organization/workspace; a role
# name pattern in another account is neither trust nor tenant authorization.
locals {
  superplane_workspace_state_keys = {
    for name, grant in var.superplane_workspace_state_grants :
    name => "${var.environment}/modules/superplane-workspaces/v2/${grant.org_id}/${grant.workspace_id}/terraform.tfstate"
  }

  terraform_state_bucket_policy = {
    Version = "2012-10-17"
    Statement = concat([{
      Sid       = "DenyInsecureTransport"
      Effect    = "Deny"
      Principal = "*"
      Action    = "s3:*"
      Resource  = ["arn:aws:s3:::${local.state_bucket}", "arn:aws:s3:::${local.state_bucket}/*"]
      Condition = { Bool = { "aws:SecureTransport" = "false" } }
      }], flatten([
      for name, grant in var.superplane_workspace_state_grants : [
        {
          Effect    = "Allow"
          Principal = { AWS = grant.role_arn }
          Action    = ["s3:GetBucketVersioning", "s3:GetBucketLocation"]
          Resource  = "arn:aws:s3:::${local.state_bucket}"
        },
        {
          Effect    = "Allow"
          Principal = { AWS = grant.role_arn }
          Action    = ["s3:ListBucket", "s3:ListBucketVersions"]
          Resource  = "arn:aws:s3:::${local.state_bucket}"
          Condition = {
            StringLike = {
              "s3:prefix" = [
                local.superplane_workspace_state_keys[name],
                "${dirname(local.superplane_workspace_state_keys[name])}/workspaces/*",
              ]
            }
          }
        },
        {
          Effect    = "Allow"
          Principal = { AWS = grant.role_arn }
          Action    = ["s3:GetObject", "s3:PutObject", "s3:DeleteObject"]
          Resource  = "arn:aws:s3:::${local.state_bucket}/${local.superplane_workspace_state_keys[name]}"
        },
      ]
    ]))
  }
}

# Keep the managed address stable for installations that already own a policy.
resource "aws_s3_bucket_policy" "terraform_state_cross_account" {
  bucket = local.state_bucket
  policy = jsonencode(local.terraform_state_bucket_policy)
}
