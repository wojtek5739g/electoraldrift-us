# DATA VM (new): Spark batch jobs and model training in Milestone 3; Redpanda and streaming in Milestone 4.
# No public services: only SSH from admin_cidrs and traffic from the private subnet are allowed.
resource "openstack_networking_port_v2" "data_private" {
  name           = "electoraldrift-data-private"
  network_id     = data.openstack_networking_network_v2.private.id
  admin_state_up = true
  fixed_ip {
    subnet_id  = data.openstack_networking_subnet_v2.private.id
    ip_address = var.data_private_ip
  }
}

resource "openstack_compute_instance_v2" "data" {
  name            = "electoraldrift-data"
  image_name      = var.image
  flavor_name     = var.data_flavor
  key_pair        = openstack_compute_keypair_v2.deployer.name
  security_groups = ["default"]

  network {
    name = "Ext-Net" # first interface: public IPv4 and default route (downloads, git, SSH)
  }
  network {
    port = openstack_networking_port_v2.data_private.id
  }

  user_data = templatefile("${path.module}/cloud-init-data.yaml.tftpl", {
    repo_url     = var.repo_url
    repo_branch  = var.repo_branch
    admin_cidrs  = var.admin_cidrs
    private_cidr = var.private_cidr
  })

  lifecycle {
    ignore_changes = [image_name, user_data]
  }
}
