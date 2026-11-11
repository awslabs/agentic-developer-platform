variable "selection" {
  description = "Exact Product and verified same-account AWS connection. Does not enroll Support or create a native profile."
  nullable    = false
  type = object({
    account_id           = string
    region               = string
    tenant_id            = string
    product_id           = string
    project_id           = string
    connection_role_name = string
    source_bucket        = string
  })
  validation {
    condition = (
      can(regex("^[0-9]{12}$", var.selection.account_id)) &&
      can(regex("^[a-z]{2}(-[a-z]+)+-[0-9]+$", var.selection.region)) &&
      alltrue([for value in [var.selection.tenant_id, var.selection.product_id, var.selection.project_id] :
      can(regex("^[A-Za-z0-9][A-Za-z0-9_.-]{1,127}$", value))]) &&
      can(regex("^[A-Za-z0-9_+=,.@-]{1,64}$", var.selection.connection_role_name)) &&
      can(regex("^[a-z0-9][a-z0-9.-]{1,61}[a-z0-9]$", var.selection.source_bucket))
    )
    error_message = "Select an exact account, region, Product, Project, connection role and archive bucket. Wildcard resources are not accepted."
  }
}
