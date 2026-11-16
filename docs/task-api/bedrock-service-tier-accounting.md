# Bedrock service-tier accounting

A successful model call can still retain its Task reservation if ADP cannot
verify its price. In particular, `service_tier: "default"` needs a documented
provider contract before ADP treats it as Standard pricing. A requested tier
alone does not prove the tier that served the request.

For GPT-6 Sol, the [AWS model card](https://docs.aws.amazon.com/bedrock/latest/userguide/model-card-openai-gpt-6-sol.md)
explicitly says that Amazon Bedrock supports only Standard, with
`service_tier: "default"`. The captured card also specifies the runtime endpoint,
Responses API path, cross-Region model IDs and supported source Regions. The
shared pricing policy recognizes that exact model on the documented
`bedrock-runtime` routes and records the contract identifier while retaining the
raw returned tier. It does not infer this meaning for other models, custom
endpoints, missing tiers, `auto`, or contradictory routing evidence.

The contract capture is
`modules/gateway/tests/pricing_policy/fixtures/aws/gpt-6-sol-tier-contract-20261114.md`;
its SHA-256 is
`320c1cb132e2c80809880c09c51185c02e6d9caacaca510e6c086010f24d56b5`.
AWS's [service-tier guide](https://docs.aws.amazon.com/bedrock/latest/userguide/service-tiers-inference.md)
independently describes `default` as Standard. The OpenAI Responses field
definition is useful API context; the AWS contract establishes Bedrock billing.

Historical estimated decisions remain valid and reproduce their original
amount. The pure `resolve_historical_service_tier` helper prepares a separate
corrected decision only when the retained source hash, model, route, usage format
and sole uncertainty match this capture. It preserves the rates, usage, source,
generation, versions and amount. It does not write accounting records or release
reservations. A stopped Task still requires an audited native usage and
settlement reconciliation, with the original receipt retained and no provider
replay. The older unknown-model credit repair is not applicable to this case.

Gateway and budget usage tracker deployments both consume `pricing_policy`.
Roll out the updated settlement verifier before emitting decisions that carry
the new contract. A fixture transport test covers a Responses call through
route capture, usage normalization, pricing, Task settlement and idempotent
receipt replay; live acceptance remains separate.
