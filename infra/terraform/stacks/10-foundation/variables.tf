variable "aws_region" {
  type        = string
  description = "One region for everything. Must offer AgentCore Runtime, SageMaker Unified Studio and your Bedrock model."
}

variable "project" {
  type    = string
  default = "datainsights"
}

variable "environment" {
  type    = string
  default = "dev"
  validation {
    condition     = can(regex("^[a-z][a-z0-9]{1,9}$", var.environment))
    error_message = "environment: lowercase letters/digits, 2-10 chars (it is part of bucket and role names)."
  }
}

variable "extra_data_domains" {
  type        = list(string)
  default     = []
  description = "Lake buckets for domains not (yet) in config/marketplace.yaml or the contracts. Normally empty: the domain list is derived from catalog_spec.json + lake_tables.json."
}

variable "vpc_cidr" {
  type    = string
  default = "10.40.0.0/16"
}

variable "az_count" {
  type    = number
  default = 3
}

variable "enable_nat_gateway" {
  type        = bool
  default     = false
  description = "SMUS notebook spaces need outbound internet (~USD 33/month while it exists). Off = lowest cost: the agents, the portal and the catalog do not need it (Query Editor without it is assumed, not verified)."
}

variable "lake_admin_arns" {
  type        = list(string)
  default     = []
  description = "IAM role/user ARNs that administer Lake Formation besides the HCP Terraform apply role -- put your own console role here or you will not see table data in the console."
}

variable "platform_role_arn" {
  type        = string
  default     = ""
  description = "The GitHub Actions platform role (bootstrap output): made a Lake Formation admin for the marketplace step."
}

variable "ephemeral" {
  type        = bool
  default     = true
  description = "Sandbox: destroy deletes buckets and the image registry even when they hold objects. false for anything you want to keep."
}

variable "monthly_budget_usd" {
  type    = number
  default = 150
}

variable "budget_alert_emails" {
  type        = list(string)
  default     = []
  description = "AWS Budgets emails these addresses at 80% forecast / 100% actual. Empty = budget with no alerts."
}
