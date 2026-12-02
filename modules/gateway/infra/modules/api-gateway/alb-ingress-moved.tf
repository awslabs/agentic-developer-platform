# Preserve legacy count indexes when selecting controller-owned frontends out.
# EC2 supports at most 16 security groups per network interface:
# https://docs.aws.amazon.com/vpc/latest/userguide/amazon-vpc-limits.html
# The variable enforces that service bound. Retained rules move in state only;
# an excluded frontend rule is an explicit, separately guarded plan deletion.

moved {
  from = aws_security_group_rule.alb_from_vpc_link[0]
  to   = aws_security_group_rule.alb_from_vpc_link["0"]
}

moved {
  from = aws_security_group_rule.alb_from_vpc_link[1]
  to   = aws_security_group_rule.alb_from_vpc_link["1"]
}

moved {
  from = aws_security_group_rule.alb_from_vpc_link[2]
  to   = aws_security_group_rule.alb_from_vpc_link["2"]
}

moved {
  from = aws_security_group_rule.alb_from_vpc_link[3]
  to   = aws_security_group_rule.alb_from_vpc_link["3"]
}

moved {
  from = aws_security_group_rule.alb_from_vpc_link[4]
  to   = aws_security_group_rule.alb_from_vpc_link["4"]
}

moved {
  from = aws_security_group_rule.alb_from_vpc_link[5]
  to   = aws_security_group_rule.alb_from_vpc_link["5"]
}

moved {
  from = aws_security_group_rule.alb_from_vpc_link[6]
  to   = aws_security_group_rule.alb_from_vpc_link["6"]
}

moved {
  from = aws_security_group_rule.alb_from_vpc_link[7]
  to   = aws_security_group_rule.alb_from_vpc_link["7"]
}

moved {
  from = aws_security_group_rule.alb_from_vpc_link[8]
  to   = aws_security_group_rule.alb_from_vpc_link["8"]
}

moved {
  from = aws_security_group_rule.alb_from_vpc_link[9]
  to   = aws_security_group_rule.alb_from_vpc_link["9"]
}

moved {
  from = aws_security_group_rule.alb_from_vpc_link[10]
  to   = aws_security_group_rule.alb_from_vpc_link["10"]
}

moved {
  from = aws_security_group_rule.alb_from_vpc_link[11]
  to   = aws_security_group_rule.alb_from_vpc_link["11"]
}

moved {
  from = aws_security_group_rule.alb_from_vpc_link[12]
  to   = aws_security_group_rule.alb_from_vpc_link["12"]
}

moved {
  from = aws_security_group_rule.alb_from_vpc_link[13]
  to   = aws_security_group_rule.alb_from_vpc_link["13"]
}

moved {
  from = aws_security_group_rule.alb_from_vpc_link[14]
  to   = aws_security_group_rule.alb_from_vpc_link["14"]
}

moved {
  from = aws_security_group_rule.alb_from_vpc_link[15]
  to   = aws_security_group_rule.alb_from_vpc_link["15"]
}

# Internal indexes belong to the unique internal list after shared groups are
# excluded, matching the former count declaration exactly.

moved {
  from = aws_security_group_rule.internal_plane_alb_from_vpc_link[0]
  to   = aws_security_group_rule.internal_plane_alb_from_vpc_link["0"]
}

moved {
  from = aws_security_group_rule.internal_plane_alb_from_vpc_link[1]
  to   = aws_security_group_rule.internal_plane_alb_from_vpc_link["1"]
}

moved {
  from = aws_security_group_rule.internal_plane_alb_from_vpc_link[2]
  to   = aws_security_group_rule.internal_plane_alb_from_vpc_link["2"]
}

moved {
  from = aws_security_group_rule.internal_plane_alb_from_vpc_link[3]
  to   = aws_security_group_rule.internal_plane_alb_from_vpc_link["3"]
}

moved {
  from = aws_security_group_rule.internal_plane_alb_from_vpc_link[4]
  to   = aws_security_group_rule.internal_plane_alb_from_vpc_link["4"]
}

moved {
  from = aws_security_group_rule.internal_plane_alb_from_vpc_link[5]
  to   = aws_security_group_rule.internal_plane_alb_from_vpc_link["5"]
}

moved {
  from = aws_security_group_rule.internal_plane_alb_from_vpc_link[6]
  to   = aws_security_group_rule.internal_plane_alb_from_vpc_link["6"]
}

moved {
  from = aws_security_group_rule.internal_plane_alb_from_vpc_link[7]
  to   = aws_security_group_rule.internal_plane_alb_from_vpc_link["7"]
}

moved {
  from = aws_security_group_rule.internal_plane_alb_from_vpc_link[8]
  to   = aws_security_group_rule.internal_plane_alb_from_vpc_link["8"]
}

moved {
  from = aws_security_group_rule.internal_plane_alb_from_vpc_link[9]
  to   = aws_security_group_rule.internal_plane_alb_from_vpc_link["9"]
}

moved {
  from = aws_security_group_rule.internal_plane_alb_from_vpc_link[10]
  to   = aws_security_group_rule.internal_plane_alb_from_vpc_link["10"]
}

moved {
  from = aws_security_group_rule.internal_plane_alb_from_vpc_link[11]
  to   = aws_security_group_rule.internal_plane_alb_from_vpc_link["11"]
}

moved {
  from = aws_security_group_rule.internal_plane_alb_from_vpc_link[12]
  to   = aws_security_group_rule.internal_plane_alb_from_vpc_link["12"]
}

moved {
  from = aws_security_group_rule.internal_plane_alb_from_vpc_link[13]
  to   = aws_security_group_rule.internal_plane_alb_from_vpc_link["13"]
}

moved {
  from = aws_security_group_rule.internal_plane_alb_from_vpc_link[14]
  to   = aws_security_group_rule.internal_plane_alb_from_vpc_link["14"]
}

moved {
  from = aws_security_group_rule.internal_plane_alb_from_vpc_link[15]
  to   = aws_security_group_rule.internal_plane_alb_from_vpc_link["15"]
}
