locals {
  name = "pomi-${var.environment}"
  data_api_hostname = coalesce(
    var.data_api_domain_name,
    "data.pomi.${var.static_ip_address}.sslip.io",
  )
  data_api_url = "https://${local.data_api_hostname}"
  app_api_hostname = coalesce(
    var.app_api_domain_name,
    "app.pomi.${var.static_ip_address}.sslip.io",
  )
  app_api_url = "https://${local.app_api_hostname}"
  keycloak_hostname = coalesce(
    var.keycloak_domain_name,
    "auth.pomi.${var.static_ip_address}.sslip.io",
  )
  keycloak_url = "https://${local.keycloak_hostname}"
  frontend_url = coalesce(var.frontend_url, "https://${var.frontend_project_name}.vercel.app")
  docs_url     = "https://${var.docs_domain_name}"
  frontend_environment_variables = {
    VITE_DATA_API_URL = {
      value   = local.data_api_url
      target  = ["production", "preview"]
      comment = "URL pública da API de dados acadêmicos do POMI"
    }
    VITE_APP_API_URL = {
      value   = local.app_api_url
      target  = ["production", "preview"]
      comment = "URL pública da API de estudante e planejamento do POMI"
    }
    VITE_KEYCLOAK_URL = {
      value   = local.keycloak_url
      target  = ["production", "preview", "development"]
      comment = "URL pública do Keycloak do planejador POMI"
    }
    VITE_KEYCLOAK_REALM = {
      value   = var.keycloak_realm
      target  = ["production", "preview", "development"]
      comment = "Realm OIDC do planejador POMI"
    }
    VITE_KEYCLOAK_CLIENT_ID = {
      value   = var.keycloak_client_id
      target  = ["production", "preview", "development"]
      comment = "Client público OIDC do frontend POMI"
    }
  }
  docs_environment_variables = {
    data_api_url = {
      key     = "PUBLIC_POMI_DATA_API_URL"
      value   = local.data_api_url
      target  = ["production", "preview"]
      comment = "URL pública da API Data usada pela documentação POMI"
    }
    try_it_production = {
      key     = "PUBLIC_POMI_DOCS_TRY_IT"
      value   = "true"
      target  = ["production"]
      comment = "Habilita requisições interativas apenas na documentação de produção"
    }
    try_it_preview = {
      key     = "PUBLIC_POMI_DOCS_TRY_IT"
      value   = "false"
      target  = ["preview", "development"]
      comment = "Desabilita requisições interativas fora da documentação de produção"
    }
  }
}

resource "vercel_project" "frontend" {
  name           = var.frontend_project_name
  framework      = "vite"
  root_directory = var.frontend_root_directory
  team_id        = var.vercel_team_id

  git_repository = {
    type = "github"
    repo = var.frontend_git_repository
  }

  lifecycle {
    ignore_changes = [
      environment,
      oidc_token_config,
      protection_bypass_for_automation_secret,
      vercel_authentication,
    ]
  }
}

resource "vercel_project_environment_variable" "frontend" {
  for_each = local.frontend_environment_variables

  project_id = vercel_project.frontend.id
  key        = each.key
  value      = each.value.value
  target     = each.value.target
  sensitive  = false
  comment    = each.value.comment
}

resource "vercel_project" "docs" {
  name      = var.docs_project_name
  framework = "astro"
  team_id   = var.vercel_team_id

  git_repository = {
    type = "github"
    repo = var.docs_git_repository
  }

  lifecycle {
    ignore_changes = [
      environment,
      oidc_token_config,
      protection_bypass_for_automation_secret,
      vercel_authentication,
    ]
  }
}

resource "vercel_project_environment_variable" "docs" {
  for_each = local.docs_environment_variables

  project_id = vercel_project.docs.id
  key        = each.value.key
  value      = each.value.value
  target     = each.value.target
  sensitive  = false
  comment    = each.value.comment
}

resource "vercel_project_domain" "docs" {
  project_id = vercel_project.docs.id
  domain     = var.docs_domain_name
  team_id    = var.vercel_team_id
}

resource "aws_s3_bucket" "backups" {
  bucket        = var.backup_bucket_name
  bucket_prefix = var.backup_bucket_name == null ? "${local.name}-postgres-backups-" : null

  tags = merge(var.tags, {
    Component = "planner-postgres-backups"
  })
}

resource "aws_s3_bucket_public_access_block" "backups" {
  bucket = aws_s3_bucket.backups.id

  block_public_acls       = true
  block_public_policy     = true
  ignore_public_acls      = true
  restrict_public_buckets = true
}

resource "aws_s3_bucket_server_side_encryption_configuration" "backups" {
  bucket = aws_s3_bucket.backups.id

  rule {
    apply_server_side_encryption_by_default {
      sse_algorithm = "AES256"
    }
  }
}

resource "aws_s3_bucket_versioning" "backups" {
  bucket = aws_s3_bucket.backups.id

  versioning_configuration {
    status = "Enabled"
  }
}

resource "aws_s3_bucket_lifecycle_configuration" "backups" {
  bucket = aws_s3_bucket.backups.id

  rule {
    id     = "expire-postgres-backups"
    status = "Enabled"

    filter {}

    expiration {
      days = var.backup_retention
    }

    noncurrent_version_expiration {
      noncurrent_days = var.backup_retention
    }
  }

  depends_on = [aws_s3_bucket_versioning.backups]
}

resource "aws_iam_user" "backup" {
  name = "${local.name}-postgres-backup"
  tags = merge(var.tags, { Component = "planner-postgres-backups" })
}

resource "aws_iam_user_policy" "backup" {
  name = "postgres-backups-bucket"
  user = aws_iam_user.backup.name
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Effect   = "Allow"
      Action   = ["s3:GetBucketLocation"]
      Resource = aws_s3_bucket.backups.arn
      }, {
      Effect   = "Allow"
      Action   = ["s3:ListBucket"]
      Resource = aws_s3_bucket.backups.arn
      Condition = {
        StringLike = { "s3:prefix" = ["postgres/*"] }
      }
      }, {
      Effect   = "Allow"
      Action   = ["s3:GetObject", "s3:PutObject"]
      Resource = "${aws_s3_bucket.backups.arn}/postgres/*"
    }]
  })
}

resource "aws_iam_access_key" "backup" {
  user = aws_iam_user.backup.name
}

resource "aws_ssm_parameter" "backup_s3_access_key" {
  name      = var.backup_s3_access_key_parameter_name
  type      = "SecureString"
  value     = aws_iam_access_key.backup.id
  overwrite = true
}

resource "aws_ssm_parameter" "backup_s3_secret_key" {
  name      = var.backup_s3_secret_key_parameter_name
  type      = "SecureString"
  value     = aws_iam_access_key.backup.secret
  overwrite = true
}

resource "aws_s3_bucket" "openobserve_logs" {
  bucket = var.openobserve_s3_bucket_name
  tags   = merge(var.tags, { Component = "openobserve-logs" })
}

resource "aws_s3_bucket_public_access_block" "openobserve_logs" {
  bucket                  = aws_s3_bucket.openobserve_logs.id
  block_public_acls       = true
  block_public_policy     = true
  ignore_public_acls      = true
  restrict_public_buckets = true
}

resource "aws_s3_bucket_server_side_encryption_configuration" "openobserve_logs" {
  bucket = aws_s3_bucket.openobserve_logs.id
  rule {
    apply_server_side_encryption_by_default {
      sse_algorithm = "AES256"
    }
  }
}

resource "aws_s3_bucket_lifecycle_configuration" "openobserve_logs" {
  bucket = aws_s3_bucket.openobserve_logs.id
  rule {
    id     = "expire-openobserve-logs"
    status = "Enabled"
    filter {}
    expiration { days = 14 }
    noncurrent_version_expiration { noncurrent_days = 14 }
  }
  depends_on = [aws_s3_bucket_versioning.openobserve_logs]
}

resource "aws_s3_bucket_versioning" "openobserve_logs" {
  bucket = aws_s3_bucket.openobserve_logs.id
  versioning_configuration {
    status = "Enabled"
  }
}

resource "aws_iam_user" "openobserve" {
  name = "${local.name}-openobserve"
  tags = merge(var.tags, { Component = "openobserve" })
}

resource "aws_iam_user_policy" "openobserve" {
  name = "openobserve-logs-bucket"
  user = aws_iam_user.openobserve.name
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Effect   = "Allow"
      Action   = ["s3:ListBucket", "s3:GetBucketLocation"]
      Resource = aws_s3_bucket.openobserve_logs.arn
      }, {
      Effect   = "Allow"
      Action   = ["s3:GetObject", "s3:PutObject", "s3:DeleteObject"]
      Resource = "${aws_s3_bucket.openobserve_logs.arn}/*"
    }]
  })
}

resource "aws_iam_access_key" "openobserve" {
  user = aws_iam_user.openobserve.name
}

resource "aws_ssm_parameter" "openobserve_s3_access_key" {
  name      = var.openobserve_s3_access_key_parameter_name
  type      = "SecureString"
  value     = aws_iam_access_key.openobserve.id
  overwrite = true
}

resource "aws_ssm_parameter" "openobserve_s3_secret_key" {
  name      = var.openobserve_s3_secret_key_parameter_name
  type      = "SecureString"
  value     = aws_iam_access_key.openobserve.secret
  overwrite = true
}
