output "work_queue_url" {
  value = aws_sqs_queue.work.url
}

output "work_queue_arn" {
  value = aws_sqs_queue.work.arn
}

output "worker_function_name" {
  value = aws_lambda_function.worker.function_name
}
