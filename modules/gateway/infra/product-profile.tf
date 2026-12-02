# The desired admission setting is account-local and survives release upgrades.
# deploy-all holds a newly rendered backend closed until its matching clients
# and schema have passed the Product activation checkpoint.
variable "product_profile_enabled" {
  type        = bool
  default     = false
  description = "Opt in to Product profile creation after compatible runtime and client deployment. Does not enable onboarding or workers."
}

resource "aws_ssm_parameter" "product_profile_enabled" {
  name  = "/adp/${var.environment}/gateway/product-profile-enabled"
  type  = "String"
  value = tostring(var.product_profile_enabled)
}
