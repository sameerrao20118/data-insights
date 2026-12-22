# AWS Context layer (opt-in, var.enable_context_layer).
#
# Terraform has no resource for AWS Context or Glue auto-discovery, so this file
# only owns what Terraform CAN own: the two IAM roles the service assumes, the
# Lake Formation grants behind them, and the SSM pointers that tell
# datainsights.deploy.context_ctl the roles are ready. The connection and agent
# context themselves are created (and destroyed) by `context_ctl` -- see
# docs/aws_context_runbook.md for the console equivalent.

variable "enable_context_layer" {
  type        = bool
  default     = false
  description = "Create the AWS Context roles/permissions and let the tools Lambda call Context. Off = nothing here exists."
}

variable "context_ssm_prefix" {
  type        = string
  default     = ""
  description = "SSM prefix context_ctl writes its ids under, e.g. /datainsights/dev/context (no trailing slash)."
}

variable "lake_bucket_arns" {
  type        = list(string)
  default     = []
  description = "Data-lake bucket ARNs the Context data-access role may read (Lake Formation still narrows it)."
}

locals {
  ctx           = var.enable_context_layer
  ctx_catalog   = "${local.arn}:glue:${local.region}:${local.account_id}:catalog"
  ctx_agent_arn = "${local.arn}:context:${local.region}:${local.account_id}:agent-context/*"
}

# --- ingestion role: assumed by Glue, pushes catalog metadata into Context -------------

data "aws_iam_policy_document" "ctx_ingestion_trust" {
  count = local.ctx ? 1 : 0
  statement {
    actions = ["sts:AssumeRole"]
    principals {
      type        = "Service"
      identifiers = ["glue.amazonaws.com"]
    }
    condition {
      test     = "StringEquals"
      variable = "aws:SourceAccount"
      values   = [local.account_id]
    }
    condition {
      test     = "ArnLike"
      variable = "aws:SourceArn"
      values   = [local.ctx_catalog, "${local.ctx_catalog}/*"]
    }
  }
}

data "aws_iam_policy_document" "ctx_ingestion" {
  count = local.ctx ? 1 : 0
  statement {
    sid       = "IngestAgentContext"
    actions   = ["context:IngestAgentContext"]
    resources = ["*"]
    condition {
      test     = "ArnLike"
      variable = "context:SourceArn"
      values   = [local.ctx_catalog, "${local.ctx_catalog}/*"]
    }
    condition {
      test     = "StringEquals"
      variable = "aws:ResourceAccount"
      values   = ["$${aws:PrincipalAccount}"]
    }
  }
  # without this Glue sends nothing and reports no error
  statement {
    sid       = "GlueSendMetadata"
    actions   = ["glue:SendMetadata"]
    resources = [local.ctx_catalog]
  }
}

resource "aws_iam_role" "ctx_ingestion" {
  count              = local.ctx ? 1 : 0
  name               = "${var.name_prefix}-context-ingestion"
  assume_role_policy = data.aws_iam_policy_document.ctx_ingestion_trust[0].json
}

resource "aws_iam_role_policy" "ctx_ingestion" {
  count  = local.ctx ? 1 : 0
  role   = aws_iam_role.ctx_ingestion[0].id
  policy = data.aws_iam_policy_document.ctx_ingestion[0].json
}

# --- data-access role: assumed by Context, runs ExecuteSql against the lake ------------

data "aws_iam_policy_document" "ctx_data_trust" {
  count = local.ctx ? 1 : 0
  statement {
    actions = ["sts:AssumeRole", "sts:SetContext"]
    principals {
      type        = "Service"
      identifiers = ["context.amazonaws.com"]
    }
    condition {
      test     = "StringEquals"
      variable = "aws:SourceAccount"
      values   = [local.account_id]
    }
    condition {
      test     = "ArnLike"
      variable = "aws:SourceArn"
      values   = ["${local.arn}:context:${local.region}:${local.account_id}:*"]
    }
  }
}

data "aws_iam_policy_document" "ctx_data" {
  count = local.ctx ? 1 : 0
  statement {
    sid     = "GlueRead"
    actions = ["glue:GetTable", "glue:GetTables", "glue:GetDatabase", "glue:GetPartitions"]
    resources = concat([local.ctx_catalog], flatten([for db in local.databases : [
      "${local.arn}:glue:${local.region}:${local.account_id}:database/${db}",
    "${local.arn}:glue:${local.region}:${local.account_id}:table/${db}/*"]]))
  }
  statement {
    sid       = "LakeFormationVendsTheData"
    actions   = ["lakeformation:GetDataAccess"]
    resources = ["*"]
  }
  statement {
    sid       = "LakeRead"
    actions   = ["s3:GetObject", "s3:ListBucket", "s3:GetBucketLocation"]
    resources = flatten([for b in var.lake_bucket_arns : [b, "${b}/*"]])
  }
  statement {
    sid       = "Kms"
    actions   = ["kms:Decrypt", "kms:DescribeKey"]
    resources = [var.kms_key_arn]
  }
}

resource "aws_iam_role" "ctx_data" {
  count              = local.ctx ? 1 : 0
  name               = "${var.name_prefix}-context-data-access"
  assume_role_policy = data.aws_iam_policy_document.ctx_data_trust[0].json
}

resource "aws_iam_role_policy" "ctx_data" {
  count  = local.ctx ? 1 : 0
  role   = aws_iam_role.ctx_data[0].id
  policy = data.aws_iam_policy_document.ctx_data[0].json
}

# the data-access role sees the same tables as the tools role, restricted columns excluded
resource "aws_lakeformation_permissions" "ctx_db" {
  for_each    = local.ctx ? local.databases : toset([])
  principal   = aws_iam_role.ctx_data[0].arn
  permissions = ["DESCRIBE"]
  database {
    name = each.value
  }
}

resource "aws_lakeformation_permissions" "ctx_tables" {
  for_each    = local.ctx ? local.tables : {}
  principal   = aws_iam_role.ctx_data[0].arn
  permissions = ["SELECT"]
  table_with_columns {
    database_name         = each.value.database
    name                  = each.value.table
    wildcard              = true
    excluded_column_names = each.value.excluded
  }
}

# --- the tools Lambda may call exactly three Context operations --------------------------

data "aws_iam_policy_document" "ctx_tools" {
  count = local.ctx ? 1 : 0
  statement {
    sid       = "ContextRead"
    actions   = ["context:SearchAgentContext", "context:TraverseAgentContext", "context:ExecuteSql"]
    resources = [local.ctx_agent_arn]
  }
  statement {
    sid       = "ContextPointers"
    actions   = ["ssm:GetParameter"]
    resources = ["${local.arn}:ssm:${local.region}:${local.account_id}:parameter${var.context_ssm_prefix}/*"]
  }
  # AgenticRetrieve runs an LLM inside the service (cost, and outside our guard); traces and
  # change-sets write to the context. None are needed to answer questions.
  statement {
    sid    = "ContextNeverTheseDeny"
    effect = "Deny"
    actions = ["context:AgenticRetrieve", "context:AgenticRetrieveStream", "context:PutTrace",
    "context:UpdateAgentContext", "context:DeleteAgentContext", "context:CreateAgentContext"]
    resources = ["*"]
  }
}

resource "aws_iam_role_policy" "ctx_tools" {
  count  = local.ctx ? 1 : 0
  role   = aws_iam_role.tools.id
  name   = "context"
  policy = data.aws_iam_policy_document.ctx_tools[0].json
}

# --- pointers the platform's `context` stage reads (it is a no-op when absent) ---------

resource "aws_ssm_parameter" "ctx_roles" {
  for_each = local.ctx ? {
    ingestion_role_arn   = aws_iam_role.ctx_ingestion[0].arn
    data_access_role_arn = aws_iam_role.ctx_data[0].arn
  } : {}
  name  = "${var.context_ssm_prefix}/${each.key}"
  type  = "String"
  value = each.value
}
