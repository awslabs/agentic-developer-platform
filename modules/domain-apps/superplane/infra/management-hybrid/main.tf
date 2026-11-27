terraform {
  required_version = ">= 1.9"
  backend "s3" {}
  required_providers {
    aws = { source = "hashicorp/aws", version = "6.65.0" }
  }
}

variable "account_id" { type = string }
variable "region" { type = string }
variable "cluster_name" { type = string }
variable "connection_name" {
  description = "Existing Product connection name when enabling the canonical hybrid execution policy."
  type        = string
  default     = null
  validation {
    condition     = var.hybrid_execution == null || can(regex("^[a-z][a-z0-9-]{0,31}$", var.connection_name))
    error_message = "Supply the actual connection name with an opted-in hybrid execution policy."
  }
}
variable "name_prefix" {
  type = string
  validation {
    condition     = can(regex("^[A-Za-z0-9_-]{1,45}$", var.name_prefix))
    error_message = "Use a stable installation-specific IAM name prefix."
  }
}
variable "subnet_id" {
  description = "Existing public subnet in the selected management cluster VPC."
  type        = string
}
variable "gateway_ami_id" {
  description = "Observed Ubuntu 24.04 amd64 AMI in the selected region; no latest image selection."
  type        = string
}
variable "gateway_instance_type" {
  description = "Small gateway with capacity for its primary and four secondary IPv4 addresses."
  type        = string
  default     = "t3.medium"
}
variable "node_tunnel_cidr" {
  type = string
  validation {
    condition     = can(cidrnetmask(var.node_tunnel_cidr)) && try(tonumber(split("/", var.node_tunnel_cidr)[1]) == 24, false)
    error_message = "Supply a reserved RFC1918 /24 for gateway and four node tunnel addresses."
  }
}
variable "pod_cidr" {
  type = string
  validation {
    condition     = can(cidrnetmask(var.pod_cidr)) && try(tonumber(split("/", var.pod_cidr)[1]) == 22, false)
    error_message = "Supply a reserved RFC1918 /22 for four Cilium /24 node slices."
  }
}
variable "route_table_ids" {
  description = "Exact existing route tables for management/API/Auto Mode subnets; only the reserved Pod CIDR route is added."
  type        = set(string)
  validation {
    condition     = length(var.route_table_ids) > 0 && length(var.route_table_ids) <= 16
    error_message = "Select the reviewed management subnet route tables."
  }
}
variable "dns_security_group_ids" {
  description = "Existing security groups of the persistent CoreDNS hosts/Pods; allow only DNS from remote Pods."
  type        = set(string)
  validation {
    condition     = length(var.dns_security_group_ids) > 0 && length(var.dns_security_group_ids) <= 8
    error_message = "Select the reviewed CoreDNS security groups."
  }
}

provider "aws" {
  region              = var.region
  allowed_account_ids = [var.account_id]
}
data "aws_eks_cluster" "selected" { name = var.cluster_name }
data "aws_subnet" "gateway" { id = var.subnet_id }
data "aws_vpc" "selected" { id = data.aws_eks_cluster.selected.vpc_config[0].vpc_id }
data "aws_ec2_instance_type" "gateway" { instance_type = var.gateway_instance_type }
data "aws_route_table" "selected" {
  for_each       = var.route_table_ids
  route_table_id = each.value
}
data "aws_security_group" "dns" {
  for_each = var.dns_security_group_ids
  id       = each.value
}
data "aws_ami" "gateway" {
  owners = ["099720109477"]
  filter {
    name   = "image-id"
    values = [var.gateway_ami_id]
  }
}
locals {
  gateway_user_data = templatefile("${path.module}/gateway-bootstrap.sh.tftpl", {
    tunnel_cidr         = var.node_tunnel_cidr
    tunnel_ip           = cidrhost(var.node_tunnel_cidr, 1)
    vpc_cidr            = data.aws_vpc.selected.cidr_block
    resolver_ip         = cidrhost(data.aws_vpc.selected.cidr_block, 2)
    pod_cidr            = var.pod_cidr
    gateway_script_gzip = base64gzip(file("${path.module}/../../executor/superplane_executor/hybrid_scripts/hybrid_wireguard.py"))
  })
  device_plugin = yamldecode(file("${path.module}/../../installation/cluster-connectivity/k8s/registered-gpu-device-plugin.yaml"))
  tags          = { DomainApp = "superplane", Installation = var.name_prefix, ManagedBy = "terraform" }
  node_name     = "${var.name_prefix}-hybrid-node"
  gateway_name  = "${var.name_prefix}-hybrid-gateway"
  cluster_arn   = "arn:aws:eks:${var.region}:${var.account_id}:cluster/${var.cluster_name}"
  vpc_cidrs     = distinct(concat([data.aws_vpc.selected.cidr_block], [for c in data.aws_vpc.selected.cidr_block_associations : c.cidr_block]))
  cidrs         = concat([var.node_tunnel_cidr, var.pod_cidr, data.aws_eks_cluster.selected.kubernetes_network_config[0].service_ipv4_cidr], local.vpc_cidrs)
  ranges = [for cidr in local.cidrs : {
    start = sum([for i, octet in split(".", cidrhost(cidr, 0)) : tonumber(octet) * pow(256, 3 - i)])
    end   = sum([for i, octet in split(".", cidrhost(cidr, -1)) : tonumber(octet) * pow(256, 3 - i)])
  }]
  disjoint = alltrue(flatten([for i, left in slice(local.ranges, 0, 2) : [for j, right in local.ranges : j <= i || left.end < right.start || right.end < left.start]]))
}

# These exact newly created objects may be imported after coordinator creation.
# Never import an existing platform node role or another application's gateway.
resource "aws_iam_role" "node" {
  name = local.node_name
  assume_role_policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Effect    = "Allow", Action = "sts:AssumeRole", Principal = { Service = "ssm.amazonaws.com" }
      Condition = { ArnLike = { "aws:SourceArn" = "arn:aws:ssm:${var.region}:${var.account_id}:*" } }
    }]
  })
  tags = local.tags
  lifecycle { prevent_destroy = true }
}
resource "aws_iam_role_policy" "node" {
  name = "describe-management-cluster"
  role = aws_iam_role.node.id
  policy = jsonencode({ Version = "2012-10-17", Statement = [
    { Effect = "Allow", Action = "eks:DescribeCluster", Resource = local.cluster_arn },
    { Effect = "Allow", Action = "eks:ListAccessEntries", Resource = local.cluster_arn }
  ] })
}
resource "aws_iam_role_policy_attachment" "node" {
  for_each   = { ecr = "AmazonEC2ContainerRegistryPullOnly", ssm = "AmazonSSMManagedInstanceCore" }
  role       = aws_iam_role.node.name
  policy_arn = "arn:aws:iam::aws:policy/${each.value}"
}
resource "aws_eks_access_entry" "node" {
  cluster_name  = var.cluster_name
  principal_arn = aws_iam_role.node.arn
  type          = "HYBRID_LINUX"
  tags          = local.tags
  lifecycle { prevent_destroy = true }
}
resource "aws_iam_role" "gateway" {
  name = local.gateway_name
  assume_role_policy = jsonencode({ Version = "2012-10-17", Statement = [
    { Effect = "Allow", Action = "sts:AssumeRole", Principal = { Service = "ec2.amazonaws.com" } }
  ] })
  tags = local.tags
  lifecycle { prevent_destroy = true }
}
resource "aws_iam_role_policy_attachment" "gateway" {
  role       = aws_iam_role.gateway.name
  policy_arn = "arn:aws:iam::aws:policy/AmazonSSMManagedInstanceCore"
}
resource "aws_iam_instance_profile" "gateway" {
  name = local.gateway_name
  role = aws_iam_role.gateway.name
}
resource "aws_security_group" "gateway" {
  name        = local.gateway_name
  description = "WireGuard transport and VPC-originated hybrid workload traffic"
  vpc_id      = data.aws_vpc.selected.id
  # Public transport authenticates peers using WireGuard keys. No public SSH.
  ingress {
    protocol    = "udp"
    from_port   = 51820
    to_port     = 51820
    cidr_blocks = ["0.0.0.0/0"]
  }
  ingress {
    protocol    = "-1"
    from_port   = 0
    to_port     = 0
    cidr_blocks = local.vpc_cidrs
  }
  egress {
    protocol    = "-1"
    from_port   = 0
    to_port     = 0
    cidr_blocks = ["0.0.0.0/0"]
  }
  tags = local.tags
}
resource "aws_network_interface" "gateway" {
  subnet_id         = var.subnet_id
  security_groups   = [aws_security_group.gateway.id]
  source_dest_check = false
  private_ips_count = 4
  tags              = local.tags
  lifecycle {
    precondition {
      condition = (
        data.aws_eks_cluster.selected.arn == local.cluster_arn &&
        data.aws_eks_cluster.selected.vpc_config[0].endpoint_private_access &&
        can(regex("^https://[A-Za-z0-9.-]+\\.eks\\.amazonaws\\.com$", data.aws_eks_cluster.selected.endpoint)) &&
        data.aws_eks_cluster.selected.kubernetes_network_config[0].ip_family == "ipv4" &&
        data.aws_subnet.gateway.vpc_id == data.aws_vpc.selected.id &&
        data.aws_subnet.gateway.map_public_ip_on_launch && local.disjoint && length(local.vpc_cidrs) == 1 &&
        alltrue([for cidr in [var.node_tunnel_cidr, var.pod_cidr] : can(regex("^(10\\.|172\\.(1[6-9]|2[0-9]|3[01])\\.|192\\.168\\.)", cidr)) && cidrhost(cidr, 0) == split("/", cidr)[0]]) &&
        data.aws_ec2_instance_type.gateway.maximum_ipv4_addresses_per_interface >= 5 &&
        data.aws_ami.gateway.architecture == "x86_64" && startswith(data.aws_ami.gateway.name, "ubuntu/images/hvm-ssd-gp3/ubuntu-noble-24.04-amd64-server-")
      )
      error_message = "Select the exact IPv4 management VPC/public Ubuntu subnet with a private eks.amazonaws.com endpoint, disjoint private CIDRs, and an amd64 gateway with four secondary IP slots."
    }
  }
}
resource "aws_eip" "gateway" {
  domain            = "vpc"
  network_interface = aws_network_interface.gateway.id
  tags              = local.tags
}
resource "aws_instance" "gateway" {
  ami                  = var.gateway_ami_id
  instance_type        = var.gateway_instance_type
  iam_instance_profile = aws_iam_instance_profile.gateway.name
  # Source/destination checking is configured on the pre-created ENI.
  network_interface {
    network_interface_id = aws_network_interface.gateway.id
    device_index         = 0
  }
  metadata_options {
    http_tokens   = "required"
    http_endpoint = "enabled"
  }
  root_block_device {
    encrypted   = true
    volume_size = 12
    volume_type = "gp3"
  }
  user_data                   = local.gateway_user_data
  user_data_replace_on_change = true
  tags                        = merge(local.tags, { Name = local.gateway_name })
  depends_on                  = [aws_eip.gateway, aws_iam_role_policy_attachment.gateway]
  lifecycle {
    prevent_destroy = true
    precondition {
      condition     = length(base64encode(local.gateway_user_data)) * 3 / 4 - (endswith(base64encode(local.gateway_user_data), "==") ? 2 : endswith(base64encode(local.gateway_user_data), "=") ? 1 : 0) <= 16384
      error_message = "Rendered gateway bootstrap must fit EC2's 16384-byte user-data limit."
    }
  }
}

resource "aws_route" "pods" {
  for_each               = var.route_table_ids
  route_table_id         = each.value
  destination_cidr_block = var.pod_cidr
  network_interface_id   = aws_network_interface.gateway.id
  lifecycle {
    precondition {
      condition     = data.aws_route_table.selected[each.key].vpc_id == data.aws_vpc.selected.id
      error_message = "Pod routes may be added only to the selected cluster VPC."
    }
  }
}
resource "aws_vpc_security_group_ingress_rule" "dns" {
  for_each          = { for pair in setproduct(var.dns_security_group_ids, ["tcp", "udp"]) : "${pair[0]}:${pair[1]}" => pair }
  security_group_id = each.value[0]
  ip_protocol       = each.value[1]
  from_port         = 53
  to_port           = 53
  cidr_ipv4         = var.pod_cidr
  description       = "Superplane hybrid Pod DNS"
  lifecycle {
    precondition {
      condition     = data.aws_security_group.dns[each.value[0]].vpc_id == data.aws_vpc.selected.id
      error_message = "DNS grants must target existing groups in the selected cluster VPC."
    }
  }
}
resource "aws_vpc_security_group_ingress_rule" "api_gateway" {
  security_group_id            = data.aws_eks_cluster.selected.vpc_config[0].cluster_security_group_id
  referenced_security_group_id = aws_security_group.gateway.id
  ip_protocol                  = "tcp"
  from_port                    = 443
  to_port                      = 443
  description                  = "Superplane hybrid gateway private EKS API"
}
resource "aws_vpc_security_group_ingress_rule" "api_pods" {
  security_group_id = data.aws_eks_cluster.selected.vpc_config[0].cluster_security_group_id
  cidr_ipv4         = var.pod_cidr
  ip_protocol       = "tcp"
  from_port         = 443
  to_port           = 443
  description       = "Superplane hybrid Pods private EKS API"
}

output "hybrid_identity" {
  value = {
    role_arn         = aws_iam_role.node.arn, role_id = aws_iam_role.node.unique_id
    trust_sha256     = sha256(aws_iam_role.node.assume_role_policy)
    access_entry_arn = aws_eks_access_entry.node.access_entry_arn
  }
}
output "gateway" {
  description = "Read wg0 public-key on this exact SSM host after cloud-init; private keys never enter Terraform."
  value = {
    instance_id = aws_instance.gateway.id, eni_id = aws_network_interface.gateway.id
    eni_mac     = aws_network_interface.gateway.mac_address, endpoint = aws_eip.gateway.public_ip
    vpc_cidr    = data.aws_vpc.selected.cidr_block, tunnel_ip = cidrhost(var.node_tunnel_cidr, 1), port = 51820
    nodes = [for index, ip in sort(tolist(setsubtract(aws_network_interface.gateway.private_ips, [aws_network_interface.gateway.private_ip]))) : {
      gateway_vpc_ip = ip, node_tunnel_ip = cidrhost(var.node_tunnel_cidr, index + 2)
    }]
  }
}
output "remote_network_config" {
  description = "Apply through the existing cluster owner; this root does not own the EKS cluster."
  value       = { remoteNodeNetworks = [{ cidrs = [var.node_tunnel_cidr] }], remotePodNetworks = [{ cidrs = [var.pod_cidr] }] }
}
output "allowed_cidrs" {
  value = concat(local.vpc_cidrs, [data.aws_eks_cluster.selected.kubernetes_network_config[0].service_ipv4_cidr, "${cidrhost(var.node_tunnel_cidr, 1)}/32"])
}
output "cilium_values" {
  description = "Pinned AWS Cilium 1.18.3-0 values; Helm rollout remains an explicit installation step."
  value = {
    # nodeadm points kubelet at Ubuntu's non-stub resolv.conf, which loses
    # resolved's per-domain WireGuard routing. Agent + API-using init containers
    # share the host network and must use its DNS stub before CNI is available.
    dnsPolicy = "Default"
    extraVolumes = [{ name = "host-resolver-stub", hostPath = {
      path = "/run/systemd/resolve/stub-resolv.conf", type = "File"
    } }]
    extraVolumeMounts = [{ name = "host-resolver-stub", mountPath = "/etc/resolv.conf", readOnly = true }]
    nodeSelector      = { "eks.amazonaws.com/compute-type" = "hybrid" }
    ipam              = { mode = "cluster-pool", operator = { clusterPoolIPv4PodCIDRList = [var.pod_cidr], clusterPoolIPv4MaskSize = 24 } }
    routingMode       = "tunnel", tunnelProtocol = "vxlan", kubeProxyReplacement = true
    k8sServiceHost    = trimprefix(data.aws_eks_cluster.selected.endpoint, "https://"), k8sServicePort = 443
    MTU               = 1280, enableIPv4Masquerade = true
    # Preserve Pod source addresses toward Auto Mode; internet egress still uses
    # node masquerading. The gateway's exact peer prefix validates Pod sources.
    ipv4NativeRoutingCIDR = data.aws_vpc.selected.cidr_block
    bpf                   = { masquerade = false, hostLegacyRouting = true }
    operator              = { replicas = 2, extraArgs = ["--operator-api-serve-addr=0.0.0.0:9234"], nodeSelector = { "eks.amazonaws.com/compute-type" = "auto" }, hostNetwork = false, unmanagedPodWatcher = { restart = false } }
    envoy                 = { enabled = false }, loadBalancer = { serviceTopology = true }
  }
}
output "coredns_configuration" {
  description = "For EKS CoreDNS addon v1.13.2-eksbuild.75, verified compatible with EKS 1.35 and Auto Mode/hybrid."
  value = {
    replicaCount = 2
    nodeSelector = { "eks.amazonaws.com/compute-type" = "auto" }
    resources    = { requests = { cpu = "100m", memory = "70Mi" }, limits = { memory = "170Mi" } }
  }
}
output "device_plugin" {
  description = "Existing pinned registered NVIDIA plugin, narrowed to hybrid hosts; installation applies this Kubernetes object."
  value = merge(local.device_plugin, { spec = merge(local.device_plugin.spec, {
    template = merge(local.device_plugin.spec.template, { spec = merge(local.device_plugin.spec.template.spec, {
      nodeSelector = merge(local.device_plugin.spec.template.spec.nodeSelector, { "eks.amazonaws.com/compute-type" = "hybrid" })
    }) })
  }) })
}
