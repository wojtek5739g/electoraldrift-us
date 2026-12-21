terraform {
  required_version = ">= 1.5"
  required_providers {
    openstack = {
      source  = "terraform-provider-openstack/openstack"
      version = "~> 3.0"
    }
    ovh = {
      source  = "ovh/ovh"
      version = "~> 2.1"
    }
    random = {
      source  = "hashicorp/random"
      version = "~> 3.6"
    }
  }
}

# VMs, ports: credentials from the OpenRC file (Public Cloud > Users & Roles > user > Download OpenStack RC file).
# Run `source openrc.sh` (Git Bash / WSL) before terraform commands.
provider "openstack" {
  auth_url = "https://auth.cloud.ovh.net/v3/"
  region   = var.region
}

# Bucket, S3 user, private network: OVHcloud API keys from https://eu.api.ovh.com/createToken/
# exported before terraform commands (never committed):
#   export OVH_ENDPOINT=ovh-eu OVH_APPLICATION_KEY=... OVH_APPLICATION_SECRET=... OVH_CONSUMER_KEY=...
provider "ovh" {}
