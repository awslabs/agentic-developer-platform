# Insights owns its bootstrap definitions. Keep the original operator backend,
# inputs and outputs so adoption does not become a cross-state transfer.
module "insights_bootstrap" {
  source = "../../modules/insights/bootstrap"

  name_prefix                        = var.name_prefix
  environment                        = var.environment
  aws_region                         = var.aws_region
  cluster_name                       = var.cluster_name
  repository                         = var.repository
  enable_insights_deployment         = var.enable_insights_deployment
  insights_evidence_kms_key_arn      = var.insights_evidence_kms_key_arn
  enable_insights_workload_ceilings  = var.enable_insights_workload_ceilings
  insights_continuous_gateway_api_id = var.insights_continuous_gateway_api_id
}

# Retain these mappings for all existing installations. They change addresses,
# never resource names or ownership of the backend. Untracked resources still
# require explicit import into the destination addresses before an access apply.
moved {
  from = aws_iam_role.insights_deployment
  to   = module.insights_bootstrap.aws_iam_role.insights_deployment
}
moved {
  from = aws_iam_role_policy.insights_deployment
  to   = module.insights_bootstrap.aws_iam_role_policy.insights_deployment
}
moved {
  from = aws_eks_access_entry.insights_deployment
  to   = module.insights_bootstrap.aws_eks_access_entry.insights_deployment
}
moved {
  from = aws_eks_access_policy_association.insights_deployment
  to   = module.insights_bootstrap.aws_eks_access_policy_association.insights_deployment
}
moved {
  from = aws_iam_policy.insights_workload_ceiling
  to   = module.insights_bootstrap.aws_iam_policy.insights_workload_ceiling
}
