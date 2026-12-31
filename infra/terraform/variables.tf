variable "region" {
  description = "AWS region (ap-southeast-1 Singapore is closest to Pakistan with all services used here)."
  type        = string
  default     = "ap-southeast-1"
}

variable "project" {
  type    = string
  default = "ai-caller"
}

variable "env" {
  description = "Environment name (prod, staging, ...). Each has its own state file and resources."
  type        = string
  default     = "prod"
}

variable "image_tag" {
  description = "Tag of the Lambda container image in ECR (set by `make deploy`)."
  type        = string
  default     = ""
}

variable "config_version" {
  description = "Hash of the settings pushed to SSM: a change makes Lambda start fresh instances that read them."
  type        = string
  default     = ""
}

variable "lambda_memory_mb" {
  description = "1024 MB: enough for pandas/openpyxl, fast imports. Free tier = 400,000 GB-seconds a month."
  type        = number
  default     = 1024
}

variable "lambda_timeout_sec" {
  description = "Twilio waits 15 s for a webhook; a turn normally takes 1-4 s."
  type        = number
  default     = 30
}

variable "log_retention_days" {
  type    = number
  default = 14
}

variable "transcript_retention_days" {
  description = "Call transcripts (names, phone numbers) in S3 are deleted after this many days."
  type        = number
  default     = 90
}

variable "warmup_enabled" {
  description = "Ping the Lambda every 5 minutes so callers rarely hit a cold start (free: ~8,700 invocations/month)."
  type        = bool
  default     = true
}

variable "ddb_read_capacity" {
  description = "Provisioned DynamoDB capacity. Table + index must stay <= 25 read and 25 write units for the always-free tier."
  type        = number
  default     = 10
}

variable "ddb_write_capacity" {
  type    = number
  default = 20
}

variable "ddb_index_capacity" {
  type    = number
  default = 5
}

variable "alert_email" {
  description = "Email for the AWS budget alert (actual or forecast spend above budget_usd). Blank = no budget."
  type        = string
  default     = ""
}

variable "budget_usd" {
  type    = number
  default = 1
}

variable "github_repo" {
  description = "owner/repo allowed to deploy from GitHub Actions via OIDC (no stored AWS keys). Blank = off."
  type        = string
  default     = ""
}
