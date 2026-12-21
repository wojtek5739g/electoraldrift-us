# Lakehouse bucket + an S3 user limited to it. The keys end up in Terraform state (kept local, git-ignored)
# and in /opt/electoraldrift/.env on the VMs (deploy/scripts/push_env.sh).
resource "ovh_cloud_project_storage" "lake" {
  service_name = var.ovh_project_id
  region_name  = var.storage_region
  name         = var.bucket_name
}

resource "ovh_cloud_project_user" "lake" {
  service_name = var.ovh_project_id
  description  = "electoraldrift-lake: S3 access for the VMs"
  role_name    = "objectstore_operator"
}

resource "ovh_cloud_project_user_s3_credential" "lake" {
  service_name = var.ovh_project_id
  user_id      = ovh_cloud_project_user.lake.id
}

resource "ovh_cloud_project_user_s3_policy" "lake" {
  service_name = var.ovh_project_id
  user_id      = ovh_cloud_project_user.lake.id
  policy = jsonencode({
    Statement = [{
      Sid    = "LakeReadWrite"
      Effect = "Allow"
      Action = [
        "s3:GetObject", "s3:PutObject", "s3:DeleteObject", "s3:ListBucket", "s3:GetBucketLocation",
        "s3:ListBucketMultipartUploads", "s3:ListMultipartUploadParts", "s3:AbortMultipartUpload",
      ]
      Resource = ["arn:aws:s3:::${var.bucket_name}", "arn:aws:s3:::${var.bucket_name}/*"]
    }]
  })
}

# Password of the serving database (letters and digits only: safe in URLs and .env files)
resource "random_password" "postgres" {
  length  = 32
  special = false
}
