mock_provider "aws" {}
mock_provider "kubernetes" {}

variables {
  account_id  = "123456789012"
  environment = "test"
  aws_region  = "us-east-1"
}

override_data {
  target = data.aws_caller_identity.current
  values = { account_id = "123456789012" }
}

override_data {
  target = data.terraform_remote_state.platform
  values = {
    outputs = {
      agent_context_codebuild_role_arns = {
        for name in ["ingestion", "codegraph-context", "litellm-proxy", "deepwiki", "context-mcp"] :
        name => "arn:aws:iam::123456789012:role/adp-test-codebuild-agent-context-${name}"
      }
    }
  }
}

# Exercise the real full root and the installer's exact named target. Do not
# stub modules: a new broad dependency must fail the Python address contract.
run "selected_context_mcp" {
  command = plan
  plan_options { target = [module.images_build] }
  variables { image_names = ["context-mcp"] }
}

run "existing_all_five_builders" {
  command = plan
  plan_options { target = [module.images_build] }
}
