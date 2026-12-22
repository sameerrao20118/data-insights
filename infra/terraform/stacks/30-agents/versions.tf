terraform {
  required_version = ">= 1.10"

  required_providers {
    aws     = { source = "hashicorp/aws", version = "~> 6.70" }
    awscc   = { source = "hashicorp/awscc", version = "~> 1.107" }
    archive = { source = "hashicorp/archive", version = "~> 2.7" }
  }

  cloud {
    workspaces {
      name = "datainsights-30-agents"
    }
  }
}

provider "aws" {
  region = var.aws_region
  default_tags {
    tags = local.tags
  }
}

provider "awscc" {
  region = var.aws_region
}
