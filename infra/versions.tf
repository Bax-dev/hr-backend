terraform {
  required_version = ">= 1.10"
  # State lives in S3 (versioned, encrypted); use_lockfile gives native S3 locking.
  backend "s3" {
    bucket       = "workiva-172170847621-tfstate"
    key          = "infra/terraform.tfstate"
    region       = "us-east-1"
    encrypt      = true
    use_lockfile = true
  }
  required_providers {
    aws = {
      source  = "hashicorp/aws"
      version = "~> 6.0"

    }
    random = {
      source  = "hashicorp/random"
      version = "~> 3.6"

    }

  }
}

provider "aws" {
  region = var.aws_region
  # Added outside Terraform (AWS partner tagging); leave it alone.
  ignore_tags {
    keys = ["aws-apn-id", " aws-apn-id"]
  }
  default_tags {
    tags = {
      Project   = var.project
      ManagedBy = "Terraform"

    }

  }
}
