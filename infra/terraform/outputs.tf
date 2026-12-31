output "function_url" {
  description = "Base URL for Twilio (voice webhook: <url>/twilio/voice, status: <url>/twilio/status)"
  value       = trimsuffix(aws_lambda_function_url.app.function_url, "/")
}

output "data_bucket" {
  value = aws_s3_bucket.data.bucket
}

output "calls_table" {
  value = aws_dynamodb_table.calls.name
}

output "ecr_repository_url" {
  value = aws_ecr_repository.app.repository_url
}

output "lambda_name" {
  value = aws_lambda_function.app.function_name
}

output "log_group" {
  value = aws_cloudwatch_log_group.lambda.name
}

output "ssm_prefix" {
  value = local.ssm_prefix
}

output "image_tag" {
  value = var.image_tag
}

output "github_deploy_role_arn" {
  value = var.github_repo != "" ? aws_iam_role.github[0].arn : ""
}

output "config_version" {
  value = var.config_version
}
