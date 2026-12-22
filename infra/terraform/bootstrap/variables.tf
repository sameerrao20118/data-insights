variable "tfc_organization" {
  type        = string
  description = "Your HCP Terraform organization (app.terraform.io/app/<this>)."
}

variable "tfc_project" {
  type    = string
  default = "datainsights"
}

variable "github_repository" {
  type        = string
  description = "owner/repo of this repository on GitHub."
}

variable "github_app_installation_name" {
  type        = string
  description = "GitHub account/org where the HCP Terraform GitHub App is installed (usually the repo owner)."
}

variable "vcs_branch" {
  type    = string
  default = "main"
}

variable "terraform_version" {
  type    = string
  default = "~> 1.14.0"
}

variable "aws_region" {
  type    = string
  default = "us-east-1"
}

variable "environment" {
  type    = string
  default = "dev"
}

variable "auto_apply" {
  type        = bool
  default     = false
  description = "false = every apply waits for a human Confirm in HCP Terraform (production-like)."
}

# --- per-stack inputs, set here once ----------------------------------------

variable "lake_admin_arns" {
  type        = list(string)
  description = "Your console role/user ARN(s): Lake Formation admin + SMUS project owner."
}

variable "bedrock_model_id" {
  type        = string
  description = "The one Bedrock model/inference-profile id the agents may call."
}

variable "budget_alert_emails" {
  type    = list(string)
  default = []
}

variable "monthly_budget_usd" {
  type    = number
  default = 150
}

variable "enable_nat_gateway" {
  type        = bool
  default     = false
  description = "~USD 33/month while up. Only SMUS notebook spaces need it."
}

variable "ephemeral" {
  type        = bool
  default     = true
  description = "Sandbox: `platform down` deletes buckets, the image registry and the SMUS domain even when they hold content."
}

variable "chain_runs" {
  type        = bool
  default     = false
  description = "true = HCP run triggers chain 10 -> 20 -> 30 on every apply. The platform workflow orders runs itself, so leave false."
}

variable "create_github_oidc_provider" {
  type        = bool
  default     = true
  description = "false if the account already has the token.actions.githubusercontent.com provider (one per account)."
}

variable "enable_smus" {
  type    = bool
  default = true
}

variable "vpc_cidr" {
  type    = string
  default = "10.40.0.0/16"
}

variable "az_count" {
  type        = number
  default     = 3
  description = "Subnets per tier. 2 is enough for a sandbox; SMUS asks for at least 2."
}

variable "smus_identity_center_enabled" {
  type        = bool
  default     = false
  description = "true = SMUS users sign in through IAM Identity Center (needs an Identity Center instance in the account)."
}

variable "gateway_semantic_tool_search" {
  type        = bool
  default     = false
  description = "AgentCore Gateway semantic tool search (AWS-native AI, billed per use). Off by default."
}

variable "enable_aws_context" {
  type        = bool
  default     = false
  description = "Opt in to the AWS Context layer (AWS-native AI, owner's sandbox only). Off by default: creates its IAM roles in 30-agents and lets the platform workflow run the `context` stage."
}

variable "enable_lab" {
  type        = bool
  default     = false
  description = "Opt in to the evaluation lab's AWS data layer and persona roles (30-agents). Off by default; the Bedrock-backed lab run is a separate, explicit workflow input."
}

variable "agent_consumer_override" {
  type        = string
  default     = ""
  description = "Normally empty: the Gateway mirrors `agent_consumer` in config/marketplace.yaml. Set to point it at another subscriber project."
}
