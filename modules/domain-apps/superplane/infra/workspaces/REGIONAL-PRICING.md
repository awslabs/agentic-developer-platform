# Regional workspace cost evidence

Workspace availability and bounded pricing are separate checks. The offline plan
checker keeps the existing us-east-1 table and selects independent Oregon and Ohio rates
from `regional-pricing.json` for us-west-2 and us-east-2. It refuses an enabled region without a
reviewed service price table, or an instance type missing from that region's table.
No EC2 multiplier is applied to other services.

The Oregon snapshot was collected on 2026-10-12 through AWS Price List
`GetProducts` in us-east-1, filtering products by `regionCode=us-west-2`. Each
quoted product records its service, SKU, usage type, effective date, rate code,
unit and undiscounted OnDemand USD price. EC2 additionally selects Linux, shared
tenancy, no preinstalled software, and used capacity status. EKS extended support
adds the published extended-support surcharge to the standard cluster charge,
consistent with https://aws.amazon.com/eks/pricing/.

The estimate includes its selected region, review date and regional quote evidence.
Usage-driven costs remain explicitly excluded; this is not a total billing cap.
Refresh each service's quotes independently when adding or updating a region.

A runtime deployment must include the JSON catalog with the workspace module.
Adding pricing support does not make an existing interrupted operation retryable:
retain its original saved plan and use an applicable, reviewed recovery procedure.

Ohio was reviewed on 2026-11-11 for an explicitly selected US workspace. Its 18
regional quotes cover all eleven supported instance types, EKS standard and
extended support, NAT, KMS, gp3, public IPv4 and interface endpoints. The AWS
EKS API confirmed 1.31–1.35 and the existing vpc-cni release in Ohio; public SSM
parameters and EC2 image metadata supplied immutable AL2023 releases in
`node-image-pins.json`. The system ECR account is recorded in
`node-network-pins.json`. Existing region image releases are unchanged.

An empty Ohio workspace with one t3.large node (50 GiB root volume), one NAT,
one public IPv4 address, two STS endpoint AZs, one standard-support EKS cluster
and one KMS key has fixed charges of approximately $189.84 per 730-hour month
($6.24 per day). Usage charges remain separate. This source review grants no
installation target, provider enrollment, native approval or execution authority;
those still bind the selected workspace and its actual saved plan.
