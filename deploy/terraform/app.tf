# APP VM (existing, public): web app + Postgres. Taken over into this state with `terraform import`
# (see the deployment manual); nothing here may force it to be recreated.
resource "openstack_compute_keypair_v2" "deployer" {
  name       = "electoraldrift-deployer"
  public_key = file(pathexpand(var.ssh_public_key_path))
}

# Firewall: the project's security-group quota is used up, so the VMs use the existing "default" group
# and the real filtering is done on each VM by ufw (cloud-init): HTTP/HTTPS open, SSH only from admin_cidrs,
# everything from the private subnet. Postgres is published only on the private IP.
resource "openstack_compute_instance_v2" "app" {
  name            = "electoraldrift-app"
  image_name      = var.image
  flavor_name     = var.flavor
  key_pair        = openstack_compute_keypair_v2.deployer.name
  security_groups = ["default"]

  network {
    name = "Ext-Net" # OVHcloud public network: gives the VM a public IPv4
  }

  user_data = templatefile("${path.module}/cloud-init-app.yaml.tftpl", {
    repo_url    = var.repo_url
    repo_branch = var.repo_branch
    admin_cidrs = var.admin_cidrs
    domain      = var.domain
  })

  lifecycle {
    # image refreshes, first-boot script and the private interface attached below must not recreate the VM
    ignore_changes = [image_name, user_data, network]
  }
}

# Private interface added to the running app VM (the VM itself is not recreated).
resource "openstack_networking_port_v2" "app_private" {
  name           = "electoraldrift-app-private"
  network_id     = data.openstack_networking_network_v2.private.id
  admin_state_up = true
  fixed_ip {
    subnet_id  = data.openstack_networking_subnet_v2.private.id
    ip_address = var.app_private_ip
  }
}

resource "openstack_compute_interface_attach_v2" "app_private" {
  instance_id = openstack_compute_instance_v2.app.id
  port_id     = openstack_networking_port_v2.app_private.id
}
