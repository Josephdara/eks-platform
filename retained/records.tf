resource "aws_dynamodb_table" "assets" {
  name                        = "${local.name_prefix}-assets"
  billing_mode                = "PAY_PER_REQUEST"
  hash_key                    = "owner_id"
  range_key                   = "asset_id"
  deletion_protection_enabled = true

  attribute {
    name = "owner_id"
    type = "S"
  }

  attribute {
    name = "asset_id"
    type = "S"
  }

  # Set only while an asset is PENDING; the first claim removes it.
  ttl {
    attribute_name = "expires_at"
    enabled        = true
  }

  lifecycle {
    prevent_destroy = true
  }
}
