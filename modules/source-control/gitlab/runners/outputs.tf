output "group_namespaces" {
  description = "Dedicated manager and job namespaces indexed by numeric group ID."
  value = {
    for group_id, binding in local.group_bindings : group_id => {
      manager = binding.manager_namespace
      jobs    = binding.job_namespace
    }
  }
}
