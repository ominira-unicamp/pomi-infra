output "data_api_url" {
  value = local.data_api_url
}

output "frontend_url" {
  value = local.frontend_url
}

output "vercel_project_id" {
  value = vercel_project.frontend.id
}

output "docs_url" {
  value = local.docs_url
}

output "docs_vercel_project_id" {
  value = vercel_project.docs.id
}

output "data_api_hostname" {
  value = local.data_api_hostname
}

output "app_api_url" {
  value = local.app_api_url
}

output "app_api_hostname" {
  value = local.app_api_hostname
}

output "keycloak_url" {
  value = local.keycloak_url
}

output "keycloak_hostname" {
  value = local.keycloak_hostname
}

output "backup_bucket" {
  value = aws_s3_bucket.backups.id
}

output "backup_s3_access_key_parameter_name" {
  value = var.backup_s3_access_key_parameter_name
}

output "backup_s3_secret_key_parameter_name" {
  value = var.backup_s3_secret_key_parameter_name
}

output "backend_repository_url" {
  value = aws_ecr_repository.backend.repository_url
}

output "injection_repository_url" {
  value = aws_ecr_repository.injection.repository_url
}

output "notifier_repository_url" {
  value = aws_ecr_repository.notifier.repository_url
}

output "smtp_password_parameter_name" { value = var.smtp_password_parameter_name }
output "smtp_host" { value = var.smtp_host }
output "smtp_port" { value = var.smtp_port }
output "smtp_user" { value = var.smtp_user }
output "smtp_from" { value = var.smtp_from }
output "log_level" { value = var.log_level }
output "openobserve_s3_bucket" { value = aws_s3_bucket.openobserve_logs.id }
output "openobserve_s3_access_key_parameter_name" { value = var.openobserve_s3_access_key_parameter_name }
output "openobserve_s3_secret_key_parameter_name" { value = var.openobserve_s3_secret_key_parameter_name }
output "openobserve_root_password_parameter_name" { value = var.openobserve_root_password_parameter_name }
