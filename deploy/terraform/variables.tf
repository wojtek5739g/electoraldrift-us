variable "region" {
  description = "OVHcloud Public Cloud region for the VMs and the private network (WAW1 = Warsaw)"
  type        = string
  default     = "WAW1"
}

variable "ovh_project_id" {
  description = "Public Cloud project ID (OS_TENANT_ID in openrc.sh, or the ID shown under the project name in the Control Panel)"
  type        = string
}

variable "flavor" {
  description = "App VM size. Must match the existing VM (d2-4); OVHcloud only resizes upward."
  type        = string
  default     = "d2-4"
}

variable "data_flavor" {
  description = "Data VM size (Spark batch jobs + training). d2-8 = 4 vCPU, 8 GB."
  type        = string
  default     = "d2-8"
}

variable "image" {
  description = "OS image name as listed in the OVHcloud catalog"
  type        = string
  default     = "Ubuntu 24.04"
}

variable "ssh_public_key_path" {
  description = "Path to your public SSH key (the same key the app VM was created with)"
  type        = string
  default     = "~/.ssh/id_ed25519.pub"
}

variable "admin_cidrs" {
  description = "IPs in CIDR form allowed to SSH, e.g. [\"89.64.1.2/32\", \"31.0.0.1/32\"] (home, university...). Find yours at https://ifconfig.me. Applied on first boot only; for running VMs use deploy/scripts/allow_ssh.sh"
  type        = list(string)
}

variable "repo_url" {
  description = "Git repository cloned onto the VMs"
  type        = string
  default     = "https://github.com/wojtek5739g/electoraldrift-us.git"
}

variable "repo_branch" {
  description = "Branch checked out on first boot"
  type        = string
  default     = "main"
}

variable "domain" {
  description = "Domain for HTTPS (an A record must point to the app VM). Empty = <ip-with-dashes>.sslip.io"
  type        = string
  default     = ""
}

# --- private network (vRack) between the two VMs
variable "private_vlan_id" {
  description = "VLAN ID of the private network inside the vRack (any free number 1-4000)"
  type        = number
  default     = 42
}

variable "private_cidr" {
  description = "Private subnet shared by the VMs"
  type        = string
  default     = "10.10.0.0/24"
}

variable "app_private_ip" {
  description = "Fixed private IP of the app VM (Postgres listens here)"
  type        = string
  default     = "10.10.0.10"
}

variable "data_private_ip" {
  description = "Fixed private IP of the data VM"
  type        = string
  default     = "10.10.0.20"
}

# --- lakehouse bucket
variable "storage_region" {
  description = "Object Storage region (WAW = Warsaw, 1-AZ)"
  type        = string
  default     = "WAW"
}

variable "bucket_name" {
  description = "Lakehouse bucket (bronze/, silver/, gold/, models/)"
  type        = string
  default     = "electoraldrift-lake"
}
