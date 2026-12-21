# Private network (vRack) between the app VM and the data VM. The vRack must be enabled once for the
# project in the Control Panel (Public Cloud > Private Network); it is free.
resource "ovh_cloud_project_network_private" "private" {
  service_name = var.ovh_project_id
  name         = "electoraldrift-private"
  regions      = [var.region]
  vlan_id      = var.private_vlan_id
}

resource "ovh_cloud_project_network_private_subnet" "private" {
  service_name = var.ovh_project_id
  network_id   = ovh_cloud_project_network_private.private.id
  region       = var.region
  network      = var.private_cidr
  start        = cidrhost(var.private_cidr, 2)
  end          = cidrhost(var.private_cidr, 254)
  dhcp         = true
  no_gateway   = true # the default route stays on the public interface
}

# The same network as seen by OpenStack (needed for ports with fixed IPs)
data "openstack_networking_network_v2" "private" {
  name       = ovh_cloud_project_network_private.private.name
  depends_on = [ovh_cloud_project_network_private_subnet.private]
}

data "openstack_networking_subnet_v2" "private" {
  network_id = data.openstack_networking_network_v2.private.id
  cidr       = var.private_cidr
}
