terraform {
  required_version = ">= 1.6"
  required_providers {
    digitalocean = {
      source  = "digitalocean/digitalocean"
      version = "~> 2.40"
    }
  }
}

# Reads the API token from the DIGITALOCEAN_TOKEN environment variable.
provider "digitalocean" {}

variable "name" {
  type    = string
  default = "agent-fleet"
}

variable "region" {
  type    = string
  default = "nyc3"
}

variable "node_size" {
  type    = string
  default = "s-2vcpu-4gb"
}

variable "node_count" {
  type    = number
  default = 3
}

data "digitalocean_kubernetes_versions" "current" {}

resource "digitalocean_kubernetes_cluster" "fleet" {
  name    = var.name
  region  = var.region
  version = data.digitalocean_kubernetes_versions.current.latest_version

  node_pool {
    name       = "${var.name}-pool"
    size       = var.node_size
    node_count = var.node_count
  }

  lifecycle {
    # A newer patch release appearing must not force a cluster replacement.
    ignore_changes = [version]
  }
}

output "cluster_name" {
  value = digitalocean_kubernetes_cluster.fleet.name
}

output "kubeconfig" {
  value     = digitalocean_kubernetes_cluster.fleet.kube_config[0].raw_config
  sensitive = true
}
