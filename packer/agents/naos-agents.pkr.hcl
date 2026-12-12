// The image a Run boots: the base image plus the agents a Run can choose, the
// agent session on the console, the default instructions, and the seal that
// removes every way in except the runner's console.

packer {
  required_version = ">= 1.16.0"

  required_plugins {
    qemu = {
      source  = "github.com/hashicorp/qemu"
      version = "= 1.1.8"
    }
  }
}

variable "build_password" {
  type      = string
  sensitive = true
}

variable "goose_version" {
  type = string
}

variable "goose_sha256" {
  type = string
}

variable "flightdeck_version" {
  type = string
}

# The full commit id of the release tag: install.sh fetches exactly that commit.
variable "flightdeck_commit" {
  type = string
  validation {
    condition     = can(regex("^[0-9a-f]{40}$", var.flightdeck_commit))
    error_message = "The flightdeck_commit variable must be 40 lowercase hex characters."
  }
}

variable "disk_size" {
  type    = string
  default = "4G"
}

# Read from the base build's SHA256SUMS; no default, so a build that skips it fails.
variable "base_sha256" {
  type = string
  validation {
    condition     = can(regex("^[0-9a-f]{64}$", var.base_sha256))
    error_message = "The base_sha256 variable must be 64 lowercase hex characters."
  }
}

variable "memory" {
  type    = number
  default = 2048
}

variable "cpus" {
  type    = number
  default = 2
}

locals {
  version          = yamldecode(file("${path.root}/../.cz.yaml")).commitizen.version
  base_image       = abspath("${path.root}/../../build/base/naos-base-${local.version}.qcow2")
  output_directory = abspath("${path.root}/../../build/agents")
  # What a Run can choose; the build checks each is installed and states them in the manifest.
  agents = jsondecode(file("${path.root}/agents.json"))
}

source "qemu" "agents" {
  iso_url          = local.base_image
  iso_checksum     = "sha256:${var.base_sha256}"
  disk_image       = true
  use_backing_file = false

  vm_name          = "naos-agents-${local.version}.qcow2"
  output_directory = local.output_directory
  format           = "qcow2"
  disk_compression = true
  # With the fstrim of seal.sh, deleted files take no room in the image.
  disk_discard = "unmap"

  disk_size      = var.disk_size
  disk_interface = "virtio"
  net_device     = "virtio-net"

  memory = var.memory
  cpus   = var.cpus
  # Bun in Claude Code needs SSE4.2, which QEMU's default CPU model lacks.
  cpu_model   = "host"
  accelerator = "kvm"
  headless    = true

  communicator = "ssh"
  ssh_username = "root"
  ssh_password = var.build_password
  ssh_timeout  = "10m"

  shutdown_command = "poweroff"

  boot_wait = "20s"
}

build {
  name    = "agents"
  sources = ["source.qemu.agents"]

  provisioner "shell" {
    inline = ["mkdir -p /tmp/naos-files"]
  }

  provisioner "file" {
    source      = "${path.root}/files/"
    destination = "/tmp/naos-files"
  }

  provisioner "shell" {
    environment_vars = [
      "GOOSE_VERSION=${var.goose_version}",
      "GOOSE_SHA256=${var.goose_sha256}",
      "FLIGHTDECK_COMMIT=${var.flightdeck_commit}",
    ]
    script = "${path.root}/files/install.sh"
  }

  provisioner "shell" {
    inline = [for agent in local.agents : "test -x /usr/local/bin/${agent.name}"]
  }

  provisioner "shell" {
    script = "${path.root}/files/seal.sh"
  }

  post-processor "manifest" {
    output     = "${local.output_directory}/manifest.json"
    strip_path = true
  }

  # Registering the image with this file tells the api which agents it carries.
  post-processor "shell-local" {
    inline = [
      "cd ${local.output_directory} && printf '{\"sha256\": \"%s\", \"console\": \"hvc0\", \"checkpoint\": true, \"tags\": [\"agent\"], \"agents\": %s}\\n' \"$(sha256sum naos-agents-${local.version}.qcow2 | cut -d' ' -f1)\" '${jsonencode(local.agents)}' > naos-agents-${local.version}.json",
    ]
  }
}
