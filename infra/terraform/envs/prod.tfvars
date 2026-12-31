# Production settings (non-secret). Secrets and app settings come from .env via SSM (`make config`).
region  = "ap-southeast-1"
project = "ai-caller"
env     = "prod"

lambda_memory_mb   = 1024
lambda_timeout_sec = 30
warmup_enabled     = false # off while testing locally (AWS kept, disconnected)

# Always-free DynamoDB: table + index <= 25 read and 25 write units.
ddb_read_capacity  = 10
ddb_write_capacity = 20
ddb_index_capacity = 5

budget_usd = 1
# github_repo = "your-github-user/ai-caller"   # turn on when the repo exists
