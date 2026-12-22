# SageMaker Unified Studio (DataZone V2 domain) as the data-mesh control
# plane, all of it generated from catalog_spec.json (config/marketplace.yaml
# + the semantic layer, datainsights/deploy/catalog_spec.py):
#   * PUBLISHER projects (each domain publishes from the project
#     marketplace.yaml names -- one per domain by default, or shared),
#     one SUBSCRIBER project per marketplace consumer, and a GOVERNANCE
#     project that owns the shared glossaries and metadata form types
#     (federated governance; it may be a publisher project too);
#   * a project profile (Tooling + Lakehouse database) every project uses;
#   * the business glossaries and the metadata form types.
#
# What Terraform does NOT do here: import each domain's tables, enrich and
# publish the assets as data products, and run subscribe -> approve. Those
# need the project environments' generated roles, which only exist after
# this applies -- datainsights/deploy/marketplace.py does it (the platform
# workflow runs it right after this stack).
#
# NOT RUN. The blueprint names (Tooling, DataLake) and their regional
# parameter keys follow the SMUS V2 docs as of 2026; a wrong one fails at
# plan time (data source lookup), not silently.
# ref: docs.aws.amazon.com/sagemaker-unified-studio/latest/adminguide/

terraform {
  required_providers {
    aws   = { source = "hashicorp/aws", version = "~> 6.70" }
    awscc = { source = "hashicorp/awscc", version = "~> 1.107" }
  }
}

variable "name_prefix" {
  type = string
}

variable "vpc_id" {
  type = string
}

variable "private_subnet_ids" {
  type = list(string)
}

variable "azs" {
  type = list(string)
}

variable "producer_domains" {
  type        = map(string)
  description = "domain -> Glue database it owns"
}

variable "producer_projects" {
  type        = map(string)
  default     = {}
  description = "domain -> the SMUS project that publishes it (catalog_spec.json producers[*].project). Missing domains get their own project."
}

variable "consumer_projects" {
  type        = map(string)
  description = "consumer project name -> description (marketplace consumers)."
}

variable "governance_project_name" {
  type    = string
  default = "governance"
}

variable "owner_arns" {
  type        = list(string)
  description = "IAM role/user ARNs made owners of every project (your console role)."
}

variable "identity_center_enabled" {
  type    = bool
  default = false
}

variable "glossaries" {
  type        = map(map(string))
  default     = {}
  description = "glossary name -> { term -> short description }."
}

variable "form_types" {
  type        = map(string)
  default     = {}
  description = "metadata form type name -> Smithy model."
}

variable "ephemeral" {
  type        = bool
  default     = false
  description = "true = destroy removes the domain and its bucket even when they still hold content (sandbox)."
}

data "aws_caller_identity" "current" {}
data "aws_region" "current" {}

locals {
  account_id = data.aws_caller_identity.current.account_id
  region     = data.aws_region.current.region
}

# --- IAM roles SMUS requires ------------------------------------------------

data "aws_iam_policy_document" "datazone_trust" {
  statement {
    actions = ["sts:AssumeRole", "sts:TagSession", "sts:SetContext"]
    principals {
      type        = "Service"
      identifiers = ["datazone.amazonaws.com"]
    }
    condition {
      test     = "StringEquals"
      variable = "aws:SourceAccount"
      values   = [local.account_id]
    }
  }
}

data "aws_iam_policy" "managed" {
  for_each = {
    domain_execution = "SageMakerStudioDomainExecutionRolePolicy"
    domain_service   = "SageMakerStudioDomainServiceRolePolicy"
    provisioning     = "SageMakerStudioProjectProvisioningRolePolicy"
    glue_access      = "AmazonDataZoneGlueManageAccessRolePolicy"
  }
  name = each.value
}

resource "aws_iam_role" "domain_execution" {
  name               = "${var.name_prefix}-smus-domain-execution"
  assume_role_policy = data.aws_iam_policy_document.datazone_trust.json
}

resource "aws_iam_role_policy_attachment" "domain_execution" {
  role       = aws_iam_role.domain_execution.name
  policy_arn = data.aws_iam_policy.managed["domain_execution"].arn
}

resource "aws_iam_role" "domain_service" {
  name               = "${var.name_prefix}-smus-domain-service"
  assume_role_policy = data.aws_iam_policy_document.datazone_trust.json
}

resource "aws_iam_role_policy_attachment" "domain_service" {
  role       = aws_iam_role.domain_service.name
  policy_arn = data.aws_iam_policy.managed["domain_service"].arn
}

resource "aws_iam_role" "provisioning" {
  name               = "${var.name_prefix}-smus-provisioning"
  assume_role_policy = data.aws_iam_policy_document.datazone_trust.json
}

resource "aws_iam_role_policy_attachment" "provisioning" {
  role       = aws_iam_role.provisioning.name
  policy_arn = data.aws_iam_policy.managed["provisioning"].arn
}

resource "aws_iam_role" "manage_access" {
  name               = "${var.name_prefix}-smus-manage-access"
  assume_role_policy = data.aws_iam_policy_document.datazone_trust.json
}

resource "aws_iam_role_policy_attachment" "manage_access" {
  role       = aws_iam_role.manage_access.name
  policy_arn = data.aws_iam_policy.managed["glue_access"].arn
}

module "bucket" {
  source        = "../secure_bucket"
  name          = "${var.name_prefix}-smus-${local.account_id}"
  force_destroy = var.ephemeral
}

# --- the domain ---------------------------------------------------------------

resource "aws_datazone_domain" "this" {
  name                  = "${var.name_prefix}-data-mesh"
  description           = "DataInsights data mesh: producer domains publish curated FDM data products; the NBA agents consume them."
  domain_version        = "V2"
  domain_execution_role = aws_iam_role.domain_execution.arn
  service_role          = aws_iam_role.domain_service.arn
  skip_deletion_check   = var.ephemeral

  dynamic "single_sign_on" {
    for_each = var.identity_center_enabled ? [1] : []
    content {
      type            = "IAM_IDC"
      user_assignment = "AUTOMATIC"
    }
  }

  depends_on = [
    aws_iam_role_policy_attachment.domain_execution,
    aws_iam_role_policy_attachment.domain_service,
  ]
}

# --- blueprints -----------------------------------------------------------------

data "aws_datazone_environment_blueprint" "this" {
  for_each  = toset(["Tooling", "DataLake"])
  domain_id = aws_datazone_domain.this.id
  name      = each.key
  managed   = true
}

resource "aws_datazone_environment_blueprint_configuration" "tooling" {
  domain_id                = aws_datazone_domain.this.id
  environment_blueprint_id = data.aws_datazone_environment_blueprint.this["Tooling"].id
  enabled_regions          = [local.region]
  provisioning_role_arn    = aws_iam_role.provisioning.arn
  manage_access_role_arn   = aws_iam_role.manage_access.arn
  regional_parameters = {
    (local.region) = {
      S3Location = "s3://${module.bucket.id}"
      VpcId      = var.vpc_id
      Subnets    = join(",", var.private_subnet_ids)
      AZs        = join(",", var.azs)
    }
  }
}

resource "aws_datazone_environment_blueprint_configuration" "datalake" {
  domain_id                = aws_datazone_domain.this.id
  environment_blueprint_id = data.aws_datazone_environment_blueprint.this["DataLake"].id
  enabled_regions          = [local.region]
  provisioning_role_arn    = aws_iam_role.provisioning.arn
  manage_access_role_arn   = aws_iam_role.manage_access.arn
  regional_parameters = {
    (local.region) = {
      S3Location = "s3://${module.bucket.id}"
    }
  }
}

# --- project profile: what every mesh project gets ------------------------------

resource "awscc_datazone_project_profile" "mesh" {
  name                   = "data-mesh-project"
  description            = "Tooling (notebooks, query editor) + a Lakehouse database. Producers publish from it; consumers subscribe into it."
  domain_identifier      = aws_datazone_domain.this.id
  domain_unit_identifier = aws_datazone_domain.this.root_domain_unit_id
  status                 = "ENABLED"

  environment_configurations = [
    {
      name                     = "Tooling"
      environment_blueprint_id = data.aws_datazone_environment_blueprint.this["Tooling"].id
      deployment_mode          = "ON_CREATE"
      deployment_order         = 0
      aws_account              = { aws_account_id = local.account_id }
      aws_region               = { region_name = local.region }
    },
    {
      name                     = "Lakehouse Database"
      environment_blueprint_id = data.aws_datazone_environment_blueprint.this["DataLake"].id
      deployment_mode          = "ON_CREATE"
      deployment_order         = 1
      aws_account              = { aws_account_id = local.account_id }
      aws_region               = { region_name = local.region }
    },
  ]

  depends_on = [
    aws_datazone_environment_blueprint_configuration.tooling,
    aws_datazone_environment_blueprint_configuration.datalake,
  ]
}

resource "aws_datazone_policy_grant" "create_projects" {
  domain_identifier = aws_datazone_domain.this.id
  entity_type       = "DOMAIN_UNIT"
  entity_identifier = aws_datazone_domain.this.root_domain_unit_id
  policy_type       = "CREATE_PROJECT_FROM_PROJECT_PROFILE"
  principal {
    user {
      all_users_grant_filter {}
    }
  }
  detail {
    create_project_from_project_profile {
      project_profiles           = [awscc_datazone_project_profile.mesh.project_profile_id]
      include_child_domain_units = true
    }
  }
}

# --- people -------------------------------------------------------------------------

resource "awscc_datazone_user_profile" "owner" {
  for_each          = toset(var.owner_arns)
  domain_identifier = aws_datazone_domain.this.id
  user_identifier   = each.key
  user_type         = can(regex(":role/", each.key)) ? "IAM_ROLE" : "IAM_USER"
  status            = "ASSIGNED"
}

# --- projects: publishers, subscribers, governance --------------------------------
# Keyed by the project's real name (hyphens), which is also its SSM key
# (smus/project/<name>) and what marketplace.py looks up.

locals {
  publisher_of = { for d, db in var.producer_domains : d => replace(lookup(var.producer_projects, d, d), "_", "-") }
  publishers = { for p in distinct(values(local.publisher_of)) : p => {
    domains   = sort([for d, proj in local.publisher_of : d if proj == p])
    databases = sort([for d, proj in local.publisher_of : var.producer_domains[d] if proj == p])
  } }
  governance_name = replace(var.governance_project_name, "_", "-")
  projects = merge(
    { for p, v in local.publishers : p => {
      description = "PUBLISHER -- domain(s) ${join(", ", v.domains)}. Owns Glue database(s) ${join(", ", v.databases)}, their DQ rules, and publishes their tables as data products."
      role        = "publisher"
      domains     = join(" ", v.domains)
    } },
    { for c, desc in var.consumer_projects : replace(c, "_", "-") => { description = desc, role = "subscriber", domains = "none" } },
    # a publisher project may also govern; it keeps its publisher description
    contains(keys(local.publishers), local.governance_name) ? {} : { (local.governance_name) = {
      description = "GOVERNANCE -- owns the shared business glossaries and metadata form types every domain uses."
      role        = "governance"
      domains     = "none"
    } },
  )
  memberships = { for pair in setproduct(keys(local.projects), var.owner_arns) : "${pair[0]}|${pair[1]}" => {
    project = pair[0]
    arn     = pair[1]
  } }
}

resource "awscc_datazone_project" "this" {
  for_each           = local.projects
  name               = each.key
  description        = each.value.description
  domain_identifier  = aws_datazone_domain.this.id
  domain_unit_id     = aws_datazone_domain.this.root_domain_unit_id
  project_profile_id = awscc_datazone_project_profile.mesh.project_profile_id
  resource_tags = [
    { key = "mesh-role", value = each.value.role },
    { key = "domains", value = each.value.domains },
  ]
  depends_on = [aws_datazone_policy_grant.create_projects]
}

resource "awscc_datazone_project_membership" "owner" {
  for_each           = local.memberships
  domain_identifier  = aws_datazone_domain.this.id
  project_identifier = awscc_datazone_project.this[each.value.project].project_id
  designation        = "PROJECT_OWNER"
  member             = { user_identifier = awscc_datazone_user_profile.owner[each.value.arn].user_profile_id }
}

# --- business glossaries + metadata form types (owned by governance) --------------

locals {
  governance_project_id = awscc_datazone_project.this[local.governance_name].project_id
  terms                 = merge([for g, terms in var.glossaries : { for t, d in terms : "${g}|${t}" => { glossary = g, term = t, description = d } }]...)
}

resource "aws_datazone_glossary" "this" {
  for_each                  = var.glossaries
  domain_identifier         = aws_datazone_domain.this.id
  owning_project_identifier = local.governance_project_id
  name                      = each.key
  status                    = "ENABLED"
}

resource "aws_datazone_glossary_term" "this" {
  for_each            = local.terms
  domain_identifier   = aws_datazone_domain.this.id
  glossary_identifier = aws_datazone_glossary.this[each.value.glossary].id
  name                = each.value.term
  short_description   = substr(each.value.description, 0, 1024)
  status              = "ENABLED"
}

resource "aws_datazone_form_type" "this" {
  for_each                  = var.form_types
  domain_identifier         = aws_datazone_domain.this.id
  owning_project_identifier = local.governance_project_id
  name                      = each.key
  description               = "Generated by datainsights/deploy/catalog_spec.py"
  status                    = "ENABLED"
  model {
    smithy = each.value
  }
}

output "domain_id" {
  value = aws_datazone_domain.this.id
}

output "portal_url" {
  value = aws_datazone_domain.this.portal_url
}

output "project_ids" {
  value = { for k, p in awscc_datazone_project.this : k => p.project_id }
}

output "publisher_projects" {
  description = "publisher project -> the domains it publishes"
  value       = { for p, v in local.publishers : p => v.domains }
}

output "project_profile_id" {
  value = awscc_datazone_project_profile.mesh.project_profile_id
}

output "glossary_ids" {
  value = { for g, r in aws_datazone_glossary.this : g => r.id }
}

output "form_type_names" {
  value = keys(aws_datazone_form_type.this)
}
