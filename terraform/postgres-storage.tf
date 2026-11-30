variable "postgres_disk_size_gb" {
  type    = number
  default = 8
}

output "postgres_disk" {
  value = module.platform.postgres_disk
}
