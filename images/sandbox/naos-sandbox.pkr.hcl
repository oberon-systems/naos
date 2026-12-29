// The image a sandbox boots: the base image plus docker and compose, the A2A
// agent the runner sends tasks to, the pipe to the runner's egress proxy, and
// the seal that removes every way in except that agent.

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
  version          = yamldecode(file("${path.root}/.cz.yaml")).commitizen.version
  base_version     = yamldecode(file("${path.root}/../agents/.cz.yaml")).commitizen.version
  base_image       = abspath("${path.root}/../../build/base/naos-base-${local.base_version}.qcow2")
  output_directory = abspath("${path.root}/../../build/sandbox")
}

source "qemu" "sandbox" {
  iso_url          = local.base_image
  iso_checksum     = "sha256:${var.base_sha256}"
  disk_image       = true
  use_backing_file = false

  vm_name          = "naos-sandbox-${local.version}.qcow2"
  output_directory = local.output_directory
  format           = "qcow2"
  disk_compression = true
  disk_discard     = "unmap"

  disk_size      = var.disk_size
  disk_interface = "virtio"
  net_device     = "virtio-net"

  memory      = var.memory
  cpus        = var.cpus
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
  name    = "sandbox"
  sources = ["source.qemu.sandbox"]

  provisioner "shell" {
    inline = ["mkdir -p /tmp/naos-files"]
  }

  provisioner "file" {
    source      = "${path.root}/files/"
    destination = "/tmp/naos-files"
  }

  provisioner "shell" {
    script = "${path.root}/files/install.sh"
  }

  provisioner "shell" {
    script = "${path.root}/files/seal.sh"
  }

  post-processor "manifest" {
    output     = "${local.output_directory}/manifest.json"
    strip_path = true
  }

  # Registering the image with this file tags it as a sandbox image.
  post-processor "shell-local" {
    inline = [
      "cd ${local.output_directory} && printf '{\"sha256\": \"%s\", \"console\": \"hvc0\", \"tags\": [\"sandbox\"]}\\n' \"$(sha256sum naos-sandbox-${local.version}.qcow2 | cut -d' ' -f1)\" > naos-sandbox-${local.version}.json",
    ]
  }
}
