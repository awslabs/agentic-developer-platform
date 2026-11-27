# Guided onboarding is optional. Core Product forms remain independently selected.
# The deployment checkpoint holds both admissions closed until schema and served
# clients match the candidate release; this parameter records the desired state.
variable "product_onboarding_enabled" {
  type        = bool
  default     = false
  description = "Enable resumable guided Product onboarding after compatible runtime/client deployment. Requires Product profiles; does not enable model guidance or provider operations."

  validation {
    condition     = !var.product_onboarding_enabled || var.product_profile_enabled
    error_message = "Product onboarding requires product_profile_enabled=true."
  }
}

resource "aws_ssm_parameter" "product_onboarding_enabled" {
  name  = "/adp/${var.environment}/gateway/product-onboarding-enabled"
  type  = "String"
  value = tostring(var.product_onboarding_enabled)
}
