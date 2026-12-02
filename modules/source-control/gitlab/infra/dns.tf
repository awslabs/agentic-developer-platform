# =============================================================================
# GitLab CE Infrastructure — DNS (Route53 Private Hosted Zone Record)
# =============================================================================

data "aws_route53_zone" "private" {
  count        = var.create_private_zone ? 0 : 1
  name         = var.route53_zone_name
  private_zone = true
  vpc_id       = local.vpc_id
}

resource "aws_route53_zone" "private" {
  count = var.create_private_zone ? 1 : 0
  name  = var.route53_zone_name
  vpc {
    vpc_id = local.vpc_id
  }
  tags = local.common_tags
}

locals {
  private_zone_id = var.create_private_zone ? aws_route53_zone.private[0].zone_id : data.aws_route53_zone.private[0].zone_id
}

resource "aws_route53_record" "gitlab" {
  zone_id = local.private_zone_id
  name    = var.gitlab_domain
  type    = "A"

  alias {
    name                   = aws_lb.gitlab.dns_name
    zone_id                = aws_lb.gitlab.zone_id
    evaluate_target_health = true
  }
}
