# Optional additional interface on the existing gateway when its original ENI
# has no spare private IPs. Own only this new interface and attachment.
variable "hybrid_gateway_interface" {
  type = object({
    source_eni_id = string
    addresses     = list(string)
    device_index  = number
  })
  default = null
  validation {
    condition = var.hybrid_gateway_interface == null ? true : (
      can(regex("^eni-[a-f0-9]{17}$", var.hybrid_gateway_interface.source_eni_id)) &&
      length(var.hybrid_gateway_interface.addresses) > 0 &&
      length(distinct(var.hybrid_gateway_interface.addresses)) == length(var.hybrid_gateway_interface.addresses) &&
      alltrue([for ip in var.hybrid_gateway_interface.addresses : can(cidrnetmask("${ip}/32"))]) &&
      var.hybrid_gateway_interface.device_index >= 1 &&
      floor(var.hybrid_gateway_interface.device_index) == var.hybrid_gateway_interface.device_index
    )
    error_message = "Select the original gateway ENI, distinct IPv4 addresses and an unused positive device index supported by the gateway."
  }
}

data "aws_network_interface" "hybrid_gateway_source" {
  count = var.hybrid_gateway_interface == null ? 0 : 1
  id    = var.hybrid_gateway_interface.source_eni_id
}

resource "aws_network_interface" "hybrid_gateway" {
  count             = var.hybrid_gateway_interface == null ? 0 : 1
  subnet_id         = data.aws_network_interface.hybrid_gateway_source[0].subnet_id
  security_groups   = data.aws_network_interface.hybrid_gateway_source[0].security_groups
  private_ips       = var.hybrid_gateway_interface.addresses
  source_dest_check = false
  description       = "Superplane retained hybrid node gateway bindings"
  tags              = { Name = "adp-superplane-${var.connection_name}-hybrid-gateway" }
  lifecycle {
    precondition {
      condition = var.hybrid_execution != null && try(
        data.aws_network_interface.hybrid_gateway_source[0].attachment[0].instance_id == var.hybrid_execution.gateway_instance_id,
        false
      )
      error_message = "The source ENI must be attached to the explicitly selected hybrid gateway."
    }
  }
}

resource "aws_network_interface_attachment" "hybrid_gateway" {
  count                = var.hybrid_gateway_interface == null ? 0 : 1
  instance_id          = var.hybrid_execution.gateway_instance_id
  network_interface_id = aws_network_interface.hybrid_gateway[0].id
  device_index         = var.hybrid_gateway_interface.device_index
}

output "hybrid_gateway_interface" {
  value = var.hybrid_gateway_interface == null ? null : {
    id        = aws_network_interface.hybrid_gateway[0].id
    mac       = aws_network_interface.hybrid_gateway[0].mac_address
    addresses = aws_network_interface.hybrid_gateway[0].private_ips
  }
}
