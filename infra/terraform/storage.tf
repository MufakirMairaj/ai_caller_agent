# ------------------------------------------------------------------ S3: the shop's files
# products.xlsx, orders.xlsx, knowledge index (data/...) and call transcripts (logs/...).
resource "aws_s3_bucket" "data" {
  bucket = "${local.name}-data-${local.account_id}"
}

resource "aws_s3_bucket_ownership_controls" "data" {
  bucket = aws_s3_bucket.data.id
  rule {
    object_ownership = "BucketOwnerEnforced"
  }
}

resource "aws_s3_bucket_public_access_block" "data" {
  bucket                  = aws_s3_bucket.data.id
  block_public_acls       = true
  block_public_policy     = true
  ignore_public_acls      = true
  restrict_public_buckets = true
}

resource "aws_s3_bucket_versioning" "data" {
  bucket = aws_s3_bucket.data.id
  versioning_configuration {
    status = "Enabled" # an overwritten orders.xlsx can always be recovered
  }
}

resource "aws_s3_bucket_server_side_encryption_configuration" "data" {
  bucket = aws_s3_bucket.data.id
  rule {
    apply_server_side_encryption_by_default {
      sse_algorithm = "AES256"
    }
  }
}

resource "aws_s3_bucket_lifecycle_configuration" "data" {
  bucket = aws_s3_bucket.data.id
  rule {
    id     = "old-versions"
    status = "Enabled"
    filter {}
    noncurrent_version_expiration {
      noncurrent_days = 30
    }
    abort_incomplete_multipart_upload {
      days_after_initiation = 1
    }
  }
  rule {
    id     = "transcript-retention"
    status = "Enabled"
    filter {
      prefix = "logs/"
    }
    expiration {
      days = var.transcript_retention_days
    }
  }
}

data "aws_iam_policy_document" "data_tls_only" {
  statement {
    sid       = "DenyInsecureTransport"
    effect    = "Deny"
    actions   = ["s3:*"]
    resources = [aws_s3_bucket.data.arn, "${aws_s3_bucket.data.arn}/*"]
    principals {
      type        = "*"
      identifiers = ["*"]
    }
    condition {
      test     = "Bool"
      variable = "aws:SecureTransport"
      values   = ["false"]
    }
  }
}

resource "aws_s3_bucket_policy" "data" {
  bucket     = aws_s3_bucket.data.id
  policy     = data.aws_iam_policy_document.data_tls_only.json
  depends_on = [aws_s3_bucket_public_access_block.data]
}

# ------------------------------------------------------------------ DynamoDB: live call state
# Provisioned capacity inside the always-free tier (25 RCU / 25 WCU per account and region).
resource "aws_dynamodb_table" "calls" {
  name           = "${local.name}-calls"
  billing_mode   = "PROVISIONED"
  read_capacity  = var.ddb_read_capacity
  write_capacity = var.ddb_write_capacity
  hash_key       = "call_id"

  attribute {
    name = "call_id"
    type = "S"
  }
  attribute {
    name = "live"
    type = "S"
  }

  global_secondary_index {
    name               = "live" # sparse: only calls in progress
    hash_key           = "live"
    projection_type    = "INCLUDE"
    non_key_attributes = ["caller", "info", "updated"]
    read_capacity      = var.ddb_index_capacity
    write_capacity     = var.ddb_index_capacity
  }

  ttl {
    attribute_name = "expires"
    enabled        = true
  }

  server_side_encryption {
    enabled = false # false = encrypted with the free AWS-owned key (true would use a paid KMS key)
  }
}
