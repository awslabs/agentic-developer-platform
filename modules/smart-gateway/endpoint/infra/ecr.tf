resource "aws_ecr_repository" "von" {
  name                 = "smart-gateway-von"
  image_tag_mutability = "MUTABLE"

  image_scanning_configuration {
    scan_on_push = true
  }
}

resource "aws_ecr_lifecycle_policy" "von" {
  repository = aws_ecr_repository.von.name

  policy = jsonencode({
    rules = [{
      rulePriority = 1
      description  = "Keep the most recent 10 images"
      selection = {
        tagStatus   = "any"
        countType   = "imageCountMoreThan"
        countNumber = 10
      }
      action = { type = "expire" }
    }]
  })
}

output "von_ecr_repository_url" {
  value = aws_ecr_repository.von.repository_url
}

resource "aws_ecr_repository" "reconciler" {
  name                 = "smart-endpoint-reconciler"
  image_tag_mutability = "MUTABLE"

  image_scanning_configuration {
    scan_on_push = true
  }
}

resource "aws_ecr_lifecycle_policy" "reconciler" {
  repository = aws_ecr_repository.reconciler.name

  policy = aws_ecr_lifecycle_policy.von.policy
}

output "reconciler_ecr_repository_url" {
  value = aws_ecr_repository.reconciler.repository_url
}
