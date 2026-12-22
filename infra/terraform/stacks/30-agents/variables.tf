variable "aws_region" {
  type = string
}

variable "project" {
  type    = string
  default = "datainsights"
}

variable "environment" {
  type    = string
  default = "dev"
}

variable "tfc_organization" {
  type = string
}

variable "foundation_workspace" {
  type    = string
  default = "datainsights-10-foundation"
}

variable "data_mesh_workspace" {
  type    = string
  default = "datainsights-20-data-mesh"
}

variable "bedrock_model_id" {
  type        = string
  description = "The ONE model the agents may call -- a Bedrock model id or cross-region inference profile id (e.g. us.<provider>.<model>). List yours: aws bedrock list-inference-profiles."
  validation {
    condition     = length(var.bedrock_model_id) > 0
    error_message = "bedrock_model_id is required (no default on purpose: choosing a paid model is a decision)."
  }
}

variable "agent_image_tag" {
  type        = string
  description = "Tag in the foundation ECR repo. Set by .github/workflows/agent-image.yml after each push."
  validation {
    condition     = length(var.agent_image_tag) > 0 && var.agent_image_tag != "latest"
    error_message = "Pin an immutable tag (the git sha the workflow pushed), never latest."
  }
}

variable "ephemeral" {
  type        = bool
  default     = true
  description = "Sandbox: destroy deletes the insights bucket even when it holds runs."
}

variable "consumer_project" {
  type        = string
  default     = ""
  description = "Override for the marketplace consumer whose subscriptions the Gateway tools may read. Empty = `agent_consumer` in config/marketplace.yaml."
}

variable "gateway_semantic_tool_search" {
  type    = bool
  default = false
}

variable "enable_aws_context" {
  type        = bool
  default     = false
  description = "Opt in to the AWS Context layer: its IAM roles/permissions here, its connection + agent context via the platform `context` stage. Off by default (CLAUDE.md: AWS-native AI is opt-in)."
}

variable "enable_lab" {
  type        = bool
  default     = false
  description = "Opt in to the evaluation lab's AWS data layer (S3 + Glue + Lake Formation + one IAM role per persona). Off by default. See docs/lab_aws.md."
}
