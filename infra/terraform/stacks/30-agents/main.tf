# Layer 3 -- the agents. Consumes the foundation (registry, KMS, Athena)
# and the data mesh (Glue databases, LF-tags, event feed) and runs the NBA
# agent container on AgentCore Runtime.

data "terraform_remote_state" "foundation" {
  backend = "remote"
  config = {
    organization = var.tfc_organization
    workspaces   = { name = var.foundation_workspace }
  }
}

data "terraform_remote_state" "mesh" {
  backend = "remote"
  config = {
    organization = var.tfc_organization
    workspaces   = { name = var.data_mesh_workspace }
  }
}

locals {
  f              = data.terraform_remote_state.foundation.outputs
  m              = data.terraform_remote_state.mesh.outputs
  catalog        = jsondecode(file("${path.module}/../20-data-mesh/catalog_spec.json"))
  agent_consumer = coalesce(var.consumer_project, local.catalog.agent_consumer)
  lab_database   = replace("${local.f.name_prefix}_lab", "-", "_")
  tags = {
    project     = var.project
    environment = var.environment
    managed_by  = "terraform"
    stack       = "30-agents"
  }
}

data "aws_caller_identity" "current" {}

# Fails the PLAN, with a clear message, if CI has not pushed this tag yet.
data "aws_ecr_image" "agent" {
  repository_name = local.f.ecr_repository.name
  image_tag       = var.agent_image_tag
}

module "agent" {
  source = "../../modules/agent_runtime"

  name_prefix           = local.f.name_prefix
  image_uri             = "${local.f.ecr_repository.url}@${data.aws_ecr_image.agent.image_digest}"
  ecr_repository_arn    = local.f.ecr_repository.arn
  kms_key_arn           = local.f.kms_key_arn
  bedrock_model_id      = var.bedrock_model_id
  athena_workgroup      = local.f.athena_workgroup
  athena_results_bucket = local.f.athena_results_bucket
  glue_databases        = local.m.glue_databases
  read_domains          = local.m.table_domains
  lf_tag_domain_key     = local.m.lf_tag_domain_key
  lake_bucket_arns      = [for d, b in local.f.lake_buckets : b.arn]
  events_s3_uri         = local.m.events_s3_uri
  ephemeral             = var.ephemeral
  extra_environment = merge({
    DATAINSIGHTS_GATEWAY_URL = module.gateway.gateway_url
    DATAINSIGHTS_MEMORY_ID   = module.gateway.memory_id
    }, var.enable_lab ? {
    # evaluation lab (infra/terraform/modules/lab_aws): the runtime assumes one role per persona
    DATAINSIGHTS_LAB_DATABASE    = local.lab_database
    DATAINSIGHTS_LAB_ROLE_PREFIX = "arn:aws:iam::${data.aws_caller_identity.current.account_id}:role/${local.f.name_prefix}-lab-"
    DATAINSIGHTS_LAB_BUCKET      = "${local.f.name_prefix}-lab-${data.aws_caller_identity.current.account_id}"
  } : {})
}

# Evaluation lab data layer: persona roles + Lake Formation boundary. Opt-in.
module "lab" {
  source = "../../modules/lab_aws"
  count  = var.enable_lab ? 1 : 0

  name_prefix           = local.f.name_prefix
  kms_key_arn           = local.f.kms_key_arn
  athena_workgroup      = local.f.athena_workgroup
  athena_results_bucket = local.f.athena_results_bucket
  runtime_role_name     = module.agent.runtime_role_name
  ephemeral             = var.ephemeral
  database_name         = local.lab_database
}

# The data marketplace as MCP tools (+ Memory). Reads exactly what the
# consumer project subscribes to in config/marketplace.yaml.
module "gateway" {
  source = "../../modules/agent_gateway"

  name_prefix              = local.f.name_prefix
  kms_key_arn              = local.f.kms_key_arn
  catalog_spec             = local.catalog
  catalog_spec_object      = { bucket = local.f.artifacts_bucket.id, key = "catalog/catalog_spec.json" }
  consumer_project         = local.agent_consumer
  glue_databases           = local.m.glue_databases
  athena_workgroup         = local.f.athena_workgroup
  athena_results_bucket    = local.f.athena_results_bucket
  insights_bucket          = { id = module.agent.insights_bucket, arn = module.agent.insights_bucket_arn }
  smus_domain_id           = try(local.m.smus.domain_id, "")
  smus_consumer_project_id = try(local.m.smus.project_ids[local.agent_consumer], "")
  runtime_role_name        = module.agent.runtime_role_name
  semantic_tool_search     = var.gateway_semantic_tool_search
  enable_context_layer     = var.enable_aws_context
  context_ssm_prefix       = "/${var.project}/${var.environment}/context"
  lake_bucket_arns         = [for d, b in local.f.lake_buckets : b.arn]
}

resource "aws_ssm_parameter" "discovery" {
  for_each = {
    "agent/runtime_arn"     = module.agent.runtime_arn
    "agent/insights_bucket" = module.agent.insights_bucket
    "agent/ledger_table"    = module.agent.ledger_table
    "agent/gateway_url"     = module.gateway.gateway_url
    "agent/memory_id"       = module.gateway.memory_id
  }
  name  = "/${var.project}/${var.environment}/${each.key}"
  type  = "String"
  value = each.value
}
