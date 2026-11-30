variable "lightsail_instance_name" {
  description = "Nome físico da instância, independente do identificador estável da plataforma."
  type        = string
  default     = null
  nullable    = true
}

variable "postgres_disk_name" {
  description = "Nome físico do disco PostgreSQL, independente do identificador estável da plataforma."
  type        = string
  default     = null
  nullable    = true
}
