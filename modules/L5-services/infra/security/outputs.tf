output "work_queue_url" {
  value = aws_sqs_queue.work.url
}

output "work_queue_arn" {
  value = aws_sqs_queue.work.arn
}

output "worker_function_name" {
  value = aws_lambda_function.worker.function_name
}

output "worker_role_arn" {
  value = aws_iam_role.worker.arn
}

output "worker_role_id" {
  value = aws_iam_role.worker.unique_id
}
