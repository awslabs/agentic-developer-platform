# Optional return routes for explicitly reserved hybrid tunnel addresses. Never
# take ownership of a shared tunnel CIDR or the cluster's existing route tables.
variable "hybrid_api_return_routes" {
  type = object({
    gateway_eni_id  = string
    route_table_ids = set(string)
    tunnel_cidrs    = set(string)
  })
  default = null
  validation {
    condition = var.hybrid_api_return_routes == null ? true : (
      can(regex("^eni-[a-f0-9]{17}$", var.hybrid_api_return_routes.gateway_eni_id)) &&
      length(var.hybrid_api_return_routes.route_table_ids) > 0 &&
      length(var.hybrid_api_return_routes.route_table_ids) <= 16 &&
      alltrue([for id in var.hybrid_api_return_routes.route_table_ids : can(regex("^rtb-[a-f0-9]{17}$", id))]) &&
      length(var.hybrid_api_return_routes.tunnel_cidrs) > 0 &&
      length(var.hybrid_api_return_routes.tunnel_cidrs) <= 16 &&
      alltrue([for cidr in var.hybrid_api_return_routes.tunnel_cidrs :
        can(cidrnetmask(cidr)) && can(regex("/32$", cidr))
      ])
    )
    error_message = "Select one existing gateway ENI, exact API route tables and explicit IPv4 /32 tunnel destinations."
  }
}

locals {
  hybrid_api_routes = var.hybrid_api_return_routes == null ? {} : {
    for pair in setproduct(var.hybrid_api_return_routes.route_table_ids, var.hybrid_api_return_routes.tunnel_cidrs) :
    "${pair[0]}|${pair[1]}" => { route_table_id = pair[0], cidr = pair[1] }
  }
}

data "aws_network_interface" "hybrid_api_gateway" {
  count = var.hybrid_api_return_routes == null ? 0 : 1
  id    = var.hybrid_api_return_routes.gateway_eni_id
}

data "aws_route_table" "hybrid_api" {
  for_each       = var.hybrid_api_return_routes == null ? toset([]) : var.hybrid_api_return_routes.route_table_ids
  route_table_id = each.value
}

resource "aws_route" "hybrid_api_return" {
  for_each               = local.hybrid_api_routes
  route_table_id         = each.value.route_table_id
  destination_cidr_block = each.value.cidr
  network_interface_id   = var.hybrid_api_return_routes.gateway_eni_id
  lifecycle {
    precondition {
      condition = var.hybrid_execution != null && try(
        data.aws_network_interface.hybrid_api_gateway[0].attachment[0].instance_id == var.hybrid_execution.gateway_instance_id &&
        data.aws_network_interface.hybrid_api_gateway[0].vpc_id == data.aws_eks_cluster.target.vpc_config[0].vpc_id,
        false
      )
      error_message = "The route target must be the selected gateway's existing ENI in the EKS VPC. The saved-plan checker verifies source/destination checking separately."
    }
    precondition {
      condition     = data.aws_route_table.hybrid_api[each.value.route_table_id].vpc_id == data.aws_eks_cluster.target.vpc_config[0].vpc_id
      error_message = "Return routes must remain in the selected EKS VPC."
    }
  }
}
