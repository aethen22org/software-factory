terraform {
  required_version = ">= 1.9.8"
  required_providers {
    aws = {
      source  = "hashicorp/aws"
      version = "5.100.0"
    }
  }
}

provider "aws" {
  region = "eu-west-1"
}

resource "aws_ebs_volume" "data" {
  availability_zone = "eu-west-1a"
  encrypted         = true
  kms_key_id        = var.key_arn
  size              = 8
  type              = "gp3"
}

variable "key_arn" {
  description = "Customer-managed encryption key for the validation-only volume"
  type        = string
}
