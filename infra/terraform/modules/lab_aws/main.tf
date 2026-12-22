# The evaluation lab's data layer on AWS (opt-in: enable_lab in 30-agents).
#
#   S3 bucket -> Glue database + tables (Parquet) -> Lake Formation
#   one IAM role PER PERSONA, trusted by the AgentCore runtime role only;
#   each persona's access is expressed as Lake Formation grants (column-level) and a
#   data-cells filter (row-level) generated from lab/config/personas.yaml -- the SAME file
#   the local data layer reads. So on AWS the boundary is IAM + Lake Formation, not Python.
#
# Genuinely enforced here vs only simulated locally: docs/lab_security.md.
# Not mapped: local "mask" (hash) has no Lake Formation equivalent, so a masked column is
# EXCLUDED on AWS (stricter than local).
#
# NOT RUN until applied through HCP Terraform. Teardown: destroy 30-agents (or `platform down`).

terraform {
  required_providers {
    aws = { source = "hashicorp/aws", version = "~> 6.70" }
  }
}

variable "name_prefix" {
  type = string
}

variable "kms_key_arn" {
  type = string
}

variable "athena_workgroup" {
  type = object({ name = string, arn = string })
}

variable "athena_results_bucket" {
  type = object({ id = string, arn = string })
}

variable "runtime_role_name" {
  type        = string
  description = "The AgentCore runtime role: the ONLY principal allowed to assume the persona roles."
}

variable "ephemeral" {
  type    = bool
  default = true
}

variable "database_name" {
  type        = string
  description = "Glue database for the lab tables (underscores, no hyphens)."
}

data "aws_caller_identity" "current" {}
data "aws_region" "current" {}
data "aws_partition" "current" {}

locals {
  account_id = data.aws_caller_identity.current.account_id
  region     = data.aws_region.current.region
  arn        = "arn:${data.aws_partition.current.partition}"
  catalog    = "${local.arn}:glue:${local.region}:${local.account_id}:catalog"

  spec     = jsondecode(file("${path.module}/lab_tables.json"))
  personas = yamldecode(file("${path.module}/../../../../lab/config/personas.yaml"))["personas"]
  tables   = { for t in local.spec.tables : t.name => t }

  # one grant per persona x table the persona may see
  grants = merge([for p, cfg in local.personas : {
    for t, pol in try(cfg.tables, {}) : "${p}.${t}" => {
      persona  = p
      table    = t
      rm_id    = try(cfg.rm_id, "")
      scoped   = try(pol.row_scope, "none") == "own_customers"
      excluded = distinct(concat(try(pol.deny_columns, []), try(pol.mask_columns, []), [for c in local.tables[t].columns : c.name if try(c.policy_column, false)]))
    } if contains(keys(local.tables), t)
  }]...)
  persona_dbs = toset([for k, g in local.grants : g.persona])
}

# --- data -----------------------------------------------------------------------------------

module "bucket" {
  source        = "../secure_bucket"
  name          = "${var.name_prefix}-lab-${local.account_id}"
  kms_key_arn   = var.kms_key_arn
  force_destroy = var.ephemeral
  tags          = { purpose = "evaluation-lab" }
}

resource "aws_lakeformation_resource" "lab" {
  arn                     = module.bucket.arn
  use_service_linked_role = true
}

resource "aws_glue_catalog_database" "lab" {
  name        = var.database_name
  description = "Evaluation lab: synthetic commercial-banking data (no real data). Owned by infra/terraform/modules/lab_aws."
}

resource "aws_glue_catalog_table" "lab" {
  for_each      = local.tables
  database_name = aws_glue_catalog_database.lab.name
  name          = each.key
  table_type    = "EXTERNAL_TABLE"
  parameters    = { EXTERNAL = "TRUE", classification = "parquet" }
  storage_descriptor {
    location      = "s3://${module.bucket.id}/lab/${each.key}/"
    input_format  = "org.apache.hadoop.hive.ql.io.parquet.MapredParquetInputFormat"
    output_format = "org.apache.hadoop.hive.ql.io.parquet.MapredParquetOutputFormat"
    ser_de_info {
      serialization_library = "org.apache.hadoop.hive.ql.io.parquet.serde.ParquetHiveSerDe"
    }
    dynamic "columns" {
      for_each = each.value.columns
      content {
        name = columns.value.name
        type = columns.value.type
      }
    }
  }
  depends_on = [aws_lakeformation_resource.lab]
}

# --- one role per persona ------------------------------------------------------------------------

data "aws_iam_role" "runtime" {
  name = var.runtime_role_name
}

data "aws_iam_policy_document" "persona_trust" {
  statement {
    actions = ["sts:AssumeRole"]
    principals {
      type        = "AWS"
      identifiers = [data.aws_iam_role.runtime.arn]
    }
  }
}

resource "aws_iam_role" "persona" {
  for_each             = local.personas
  name                 = "${var.name_prefix}-lab-${replace(each.key, "_", "-")}"
  assume_role_policy   = data.aws_iam_policy_document.persona_trust.json
  max_session_duration = 3600
  tags                 = { persona = each.key }
}

data "aws_iam_policy_document" "persona" {
  statement {
    sid       = "Athena"
    actions   = ["athena:StartQueryExecution", "athena:GetQueryExecution", "athena:GetQueryResults", "athena:StopQueryExecution", "athena:GetWorkGroup"]
    resources = [var.athena_workgroup.arn]
  }
  statement {
    sid       = "CatalogMetadata"
    actions   = ["glue:GetDatabase", "glue:GetDatabases", "glue:GetTable", "glue:GetTables", "glue:GetPartitions"]
    resources = [local.catalog, "${local.arn}:glue:${local.region}:${local.account_id}:database/${var.database_name}", "${local.arn}:glue:${local.region}:${local.account_id}:table/${var.database_name}/*"]
  }
  statement {
    sid       = "LakeFormationVendsTheData"
    actions   = ["lakeformation:GetDataAccess"]
    resources = ["*"]
  }
  statement {
    sid       = "AthenaResults"
    actions   = ["s3:GetObject", "s3:PutObject", "s3:ListBucket", "s3:GetBucketLocation", "s3:AbortMultipartUpload"]
    resources = [var.athena_results_bucket.arn, "${var.athena_results_bucket.arn}/agents/*"]
  }
  statement {
    sid       = "Kms"
    actions   = ["kms:Decrypt", "kms:GenerateDataKey", "kms:DescribeKey"]
    resources = [var.kms_key_arn]
  }
}

resource "aws_iam_role_policy" "persona" {
  for_each = local.personas
  role     = aws_iam_role.persona[each.key].id
  policy   = data.aws_iam_policy_document.persona.json
}

# the runtime may assume exactly these roles (and read nothing of the lab bucket itself)
data "aws_iam_policy_document" "runtime_assume" {
  statement {
    sid       = "AssumeLabPersonas"
    actions   = ["sts:AssumeRole"]
    resources = [for r in aws_iam_role.persona : r.arn]
  }
}

resource "aws_iam_role_policy" "runtime_assume" {
  name   = "lab-personas"
  role   = var.runtime_role_name
  policy = data.aws_iam_policy_document.runtime_assume.json
}

# --- Lake Formation: the persona boundary ------------------------------------------------------------

resource "aws_lakeformation_permissions" "db" {
  for_each    = local.persona_dbs
  principal   = aws_iam_role.persona[each.value].arn
  permissions = ["DESCRIBE"]
  database {
    name = aws_glue_catalog_database.lab.name
  }
}

resource "aws_lakeformation_permissions" "plain" {
  for_each    = { for k, g in local.grants : k => g if !g.scoped }
  principal   = aws_iam_role.persona[each.value.persona].arn
  permissions = ["SELECT"]
  table_with_columns {
    database_name         = aws_glue_catalog_database.lab.name
    name                  = aws_glue_catalog_table.lab[each.value.table].name
    wildcard              = true
    excluded_column_names = each.value.excluded
  }
}

# row scope: the RM sees only rows whose (policy) rm_id is theirs
resource "aws_lakeformation_data_cells_filter" "scoped" {
  for_each = { for k, g in local.grants : k => g if g.scoped }
  table_data {
    database_name    = aws_glue_catalog_database.lab.name
    name             = replace("${each.value.persona}_${each.value.table}", "_", "-")
    table_catalog_id = local.account_id
    table_name       = aws_glue_catalog_table.lab[each.value.table].name
    row_filter {
      filter_expression = "rm_id = '${each.value.rm_id}'"
    }
    column_wildcard {
      excluded_column_names = each.value.excluded
    }
  }
}

resource "aws_lakeformation_permissions" "scoped" {
  for_each    = aws_lakeformation_data_cells_filter.scoped
  principal   = aws_iam_role.persona[local.grants[each.key].persona].arn
  permissions = ["SELECT"]
  data_cells_filter {
    database_name    = aws_glue_catalog_database.lab.name
    table_name       = aws_glue_catalog_table.lab[local.grants[each.key].table].name
    table_catalog_id = local.account_id
    name             = each.value.table_data[0].name
  }
}

output "bucket" {
  value = module.bucket.id
}

output "database" {
  value = aws_glue_catalog_database.lab.name
}

output "persona_role_arns" {
  value = { for p, r in aws_iam_role.persona : p => r.arn }
}
