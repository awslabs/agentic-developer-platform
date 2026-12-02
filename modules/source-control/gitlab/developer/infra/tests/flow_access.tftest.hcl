mock_provider "aws" {}

variables {
  account_id                = "123456789012"
  aws_region                = "us-east-1"
  environment               = "test"
  gateway_role_name         = "gateway"
  home_reconciler_role_name = "home"
  operator_role_arns        = ["arn:aws:iam::123456789012:role/operator"]
  project_ids               = [5, 6]
}

override_data {
  target = data.aws_iam_role.gateway
  values = { name = "gateway", arn = "arn:aws:iam::123456789012:role/gateway" }
}
override_data {
  target = data.aws_iam_role.home
  values = { name = "home", arn = "arn:aws:iam::123456789012:role/home" }
}
override_resource {
  target          = aws_secretsmanager_secret.project["5"]
  override_during = plan
  values          = { arn = "arn:aws:secretsmanager:us-east-1:123456789012:secret:project-5-AbCdEf" }
}
override_resource {
  target          = aws_secretsmanager_secret.project["6"]
  override_during = plan
  values          = { arn = "arn:aws:secretsmanager:us-east-1:123456789012:secret:project-6-AbCdEf" }
}

run "no_implicit_flow_access" {
  command = plan
  assert {
    condition     = length(aws_iam_role_policy.flow_engine) == 0 && length(data.aws_iam_role.flow_engine) == 0
    error_message = "Existing registrations must not implicitly grant engine access."
  }
  assert {
    condition     = jsondecode(aws_secretsmanager_secret_policy.project["5"].policy).Statement[0].Condition.ArnNotEquals["aws:PrincipalArn"] == ["arn:aws:iam::123456789012:role/gateway", "arn:aws:iam::123456789012:role/operator"]
    error_message = "Existing credential readers must remain unchanged by default."
  }
}

run "select_one_registered_project" {
  command = plan
  variables {
    flow_engine_role_name = "tick"
    flow_project_ids      = [5]
  }
  override_data {
    target = data.aws_iam_role.flow_engine[0]
    values = { name = "tick", arn = "arn:aws:iam::123456789012:role/tick" }
  }
  assert {
    condition = jsondecode(aws_iam_role_policy.flow_engine[0].policy) == jsondecode(jsonencode({ Version = "2012-10-17", Statement = [
      { Effect = "Allow", Action = "secretsmanager:GetSecretValue", Resource = ["arn:aws:secretsmanager:us-east-1:123456789012:secret:project-5-AbCdEf"] },
      { Effect = "Allow", Action = "ssm:GetParameter", Resource = "arn:aws:ssm:us-east-1:123456789012:parameter/adp/test/gateway/model-root-bindings" }
    ] }))
    error_message = "The engine may read only the chosen credential and exact registration parameter."
  }
  assert {
    condition     = contains(jsondecode(aws_secretsmanager_secret_policy.project["5"].policy).Statement[0].Condition.ArnNotEquals["aws:PrincipalArn"], "arn:aws:iam::123456789012:role/tick") && !contains(jsondecode(aws_secretsmanager_secret_policy.project["6"].policy).Statement[0].Condition.ArnNotEquals["aws:PrincipalArn"], "arn:aws:iam::123456789012:role/tick")
    error_message = "Other project credentials must remain inaccessible to the engine."
  }
  assert {
    condition     = jsondecode(aws_secretsmanager_secret_policy.project["5"].policy).Statement[1].Condition.ArnNotEquals["aws:PrincipalArn"] == ["arn:aws:iam::123456789012:role/operator"]
    error_message = "Engine read access must never add credential write access."
  }
}

run "unregistered_project_refused" {
  command = plan
  variables {
    flow_engine_role_name = "tick"
    flow_project_ids      = [7]
  }
  expect_failures = [var.flow_project_ids]
}

run "missing_engine_refused" {
  command = plan
  variables {
    flow_project_ids = [5]
  }
  expect_failures = [var.flow_project_ids]
}
