locals {
  site_address = var.domain != "" ? var.domain : "${replace(openstack_compute_instance_v2.app.access_ip_v4, ".", "-")}.sslip.io"
}

output "url" {
  value = "https://${local.site_address}"
}

output "app_public_ip" {
  value = openstack_compute_instance_v2.app.access_ip_v4
}

output "data_public_ip" {
  value = openstack_compute_instance_v2.data.access_ip_v4
}

output "app_private_ip" {
  value = var.app_private_ip
}

output "data_private_ip" {
  value = var.data_private_ip
}

output "ssh_app" {
  value = "ssh ubuntu@${openstack_compute_instance_v2.app.access_ip_v4}"
}

output "ssh_data" {
  value = "ssh ubuntu@${openstack_compute_instance_v2.data.access_ip_v4}"
}

output "bucket" {
  value = ovh_cloud_project_storage.lake.name
}

output "s3_region" {
  value = lower(var.storage_region)
}

output "s3_endpoint" {
  value = "https://s3.${lower(var.storage_region)}.io.cloud.ovh.net"
}

output "s3_access_key" {
  value     = ovh_cloud_project_user_s3_credential.lake.access_key_id
  sensitive = true
}

output "s3_secret_key" {
  value     = ovh_cloud_project_user_s3_credential.lake.secret_access_key
  sensitive = true
}

output "postgres_password" {
  value     = random_password.postgres.result
  sensitive = true
}
