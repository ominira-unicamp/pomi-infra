variable "postgres_disk_size_gb" {
  type    = number
  default = 8

  validation {
    condition     = var.postgres_disk_size_gb >= 8 && var.postgres_disk_size_gb <= 16384 && floor(var.postgres_disk_size_gb) == var.postgres_disk_size_gb
    error_message = "postgres_disk_size_gb deve ser um inteiro entre 8 e 16384."
  }
}

resource "aws_lightsail_disk" "postgres" {
  name              = coalesce(var.postgres_disk_name, "${var.name}-postgres")
  availability_zone = aws_lightsail_instance.backend.availability_zone
  size_in_gb        = var.postgres_disk_size_gb
  tags              = merge(var.tags, { Component = "postgres-storage" })

  lifecycle {
    prevent_destroy = true
  }
}

resource "aws_lightsail_disk_attachment" "postgres" {
  disk_name     = aws_lightsail_disk.postgres.name
  instance_name = aws_lightsail_instance.backend.name
  disk_path     = "/dev/xvdf"
}

output "postgres_disk" {
  value = {
    name              = aws_lightsail_disk.postgres.name
    size_gb           = aws_lightsail_disk.postgres.size_in_gb
    availability_zone = aws_lightsail_disk.postgres.availability_zone
    instance_name     = aws_lightsail_instance.backend.name
    attachment_path   = aws_lightsail_disk_attachment.postgres.disk_path
  }
}
