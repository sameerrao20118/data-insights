# AgentCore Gateway: the data marketplace as MCP tools, for any agent or
# app (and the NBA runtime itself). Plus AgentCore Memory for session
# experiments.
#
#   Gateway (MCP, AWS_IAM auth)
#     └─ target "marketplace" -> Lambda infra/lambda/marketplace_tools
#          search_data_products | describe_data_product | explain_term
#          query_data_product (sql_guard -> Athena) | get_nba_recommendations
#
# What the Lambda can read: exactly the tables of the data products the
# consumer project subscribes to (config/marketplace.yaml), with every
# restricted column excluded by Lake Formation -- not only by sql_guard.
#
# Cost when idle: none (Gateway, Lambda and Memory bill per use).
# NOT RUN until 30-agents applies.

terraform {
  required_providers {
    aws     = { source = "hashicorp/aws", version = "~> 6.70" }
    awscc   = { source = "hashicorp/awscc", version = "~> 1.107" }
    archive = { source = "hashicorp/archive", version = "~> 2.7" }
  }
}

variable "name_prefix" {
  type = string
}

variable "kms_key_arn" {
  type = string
}

variable "catalog_spec" {
  type        = any
  description = "decoded catalog_spec.json"
}

variable "catalog_spec_object" {
  type        = object({ bucket = string, key = string })
  description = "where 20-data-mesh uploaded catalog_spec.json"
}

variable "consumer_project" {
  type    = string
  default = "nba-agents"
}

variable "glue_databases" {
  type        = map(string)
  description = "domain -> Glue database"
}

variable "athena_workgroup" {
  type = object({ name = string, arn = string })
}

variable "athena_results_bucket" {
  type = object({ id = string, arn = string })
}

variable "insights_bucket" {
  type = object({ id = string, arn = string })
}

variable "smus_domain_id" {
  type    = string
  default = ""
}

variable "smus_consumer_project_id" {
  type    = string
  default = ""
}

variable "runtime_role_name" {
  type        = string
  description = "The NBA runtime's role: it may call this Gateway and use the Memory."
}

variable "semantic_tool_search" {
  type        = bool
  default     = false
  description = "Gateway semantic tool search (an x_amz_bedrock_agentcore_search tool). Off = no embedding cost; turn on to try it."
}

variable "memory_event_expiry_days" {
  type    = number
  default = 7
}

data "aws_caller_identity" "current" {}
data "aws_region" "current" {}
data "aws_partition" "current" {}

locals {
  account_id = data.aws_caller_identity.current.account_id
  region     = data.aws_region.current.region
  arn        = "arn:${data.aws_partition.current.partition}"
  base       = replace(var.name_prefix, "-", "_")

  products = var.catalog_spec.consumers[var.consumer_project].subscribes
  # every table the consumer subscribes to -> its database and excluded (restricted) columns
  tables = merge([for p in local.products : {
    for t in var.catalog_spec.data_products[p].assets : "${var.catalog_spec.data_products[p].domain}.${t}" => {
      database = var.glue_databases[var.catalog_spec.data_products[p].domain]
      table    = t
      excluded = [for c, v in var.catalog_spec.assets["${var.catalog_spec.data_products[p].domain}.${t}"].columns : c if v.restricted]
    }
  }]...)
  databases  = toset([for t in local.tables : t.database])
  restricted = sort(distinct(flatten([for t in local.tables : t.excluded])))
  tools      = jsondecode(file("${path.module}/../../../lambda/marketplace_tools/tools.json"))
  smus       = var.smus_domain_id != "" && var.smus_consumer_project_id != ""
}

# --- the tools Lambda -----------------------------------------------------------------

data "archive_file" "tools" {
  type        = "zip"
  source_dir  = "${path.module}/../../../lambda/marketplace_tools"
  output_path = "${path.root}/.build/marketplace_tools.zip"
  excludes    = ["tools.json", "__pycache__"]
}

data "aws_iam_policy_document" "lambda_trust" {
  statement {
    actions = ["sts:AssumeRole"]
    principals {
      type        = "Service"
      identifiers = ["lambda.amazonaws.com"]
    }
  }
}

resource "aws_iam_role" "tools" {
  name               = "${var.name_prefix}-marketplace-tools"
  assume_role_policy = data.aws_iam_policy_document.lambda_trust.json
}

resource "aws_cloudwatch_log_group" "tools" {
  name              = "/aws/lambda/${var.name_prefix}-marketplace-tools"
  retention_in_days = 7
}

data "aws_iam_policy_document" "tools" {
  statement {
    sid       = "Logs"
    actions   = ["logs:CreateLogStream", "logs:PutLogEvents"]
    resources = ["${aws_cloudwatch_log_group.tools.arn}:*"]
  }
  statement {
    sid       = "SemanticLayer"
    actions   = ["s3:GetObject"]
    resources = ["${local.arn}:s3:::${var.catalog_spec_object.bucket}/${var.catalog_spec_object.key}"]
  }
  statement {
    sid       = "NbaWorklist"
    actions   = ["s3:GetObject"]
    resources = ["${var.insights_bucket.arn}/insights/latest/*"]
  }
  statement {
    sid       = "Athena"
    actions   = ["athena:StartQueryExecution", "athena:GetQueryExecution", "athena:GetQueryResults", "athena:StopQueryExecution", "athena:GetWorkGroup"]
    resources = [var.athena_workgroup.arn]
  }
  statement {
    sid       = "AthenaResults"
    actions   = ["s3:GetObject", "s3:PutObject", "s3:ListBucket", "s3:GetBucketLocation", "s3:AbortMultipartUpload"]
    resources = [var.athena_results_bucket.arn, "${var.athena_results_bucket.arn}/agents/*"]
  }
  statement {
    sid     = "CatalogMetadata"
    actions = ["glue:GetDatabase", "glue:GetDatabases", "glue:GetTable", "glue:GetTables", "glue:GetPartitions"]
    resources = concat(["${local.arn}:glue:${local.region}:${local.account_id}:catalog"],
      flatten([for db in local.databases : ["${local.arn}:glue:${local.region}:${local.account_id}:database/${db}",
    "${local.arn}:glue:${local.region}:${local.account_id}:table/${db}/*"]]))
  }
  statement {
    sid       = "LakeFormationVendsTheData"
    actions   = ["lakeformation:GetDataAccess"]
    resources = ["*"]
  }
  statement {
    sid       = "MarketplaceSearch"
    actions   = ["datazone:SearchListings", "datazone:GetListing"]
    resources = ["*"]
  }
  statement {
    sid       = "Kms"
    actions   = ["kms:Decrypt", "kms:GenerateDataKey", "kms:DescribeKey"]
    resources = [var.kms_key_arn]
  }
}

resource "aws_iam_role_policy" "tools" {
  role   = aws_iam_role.tools.id
  policy = data.aws_iam_policy_document.tools.json
}

resource "aws_lambda_function" "tools" {
  function_name    = "${var.name_prefix}-marketplace-tools"
  role             = aws_iam_role.tools.arn
  runtime          = "python3.13"
  architectures    = ["arm64"]
  handler          = "handler.lambda_handler"
  filename         = data.archive_file.tools.output_path
  source_code_hash = data.archive_file.tools.output_base64sha256
  timeout          = 60
  memory_size      = 256
  environment {
    variables = {
      CATALOG_SPEC_URI   = "s3://${var.catalog_spec_object.bucket}/${var.catalog_spec_object.key}"
      INSIGHTS_S3_URI    = "s3://${var.insights_bucket.id}/insights"
      ATHENA_WORKGROUP   = var.athena_workgroup.name
      ALLOWED_DATABASES  = join(",", sort(tolist(local.databases)))
      RESTRICTED_COLUMNS = join(",", local.restricted)
      SMUS_DOMAIN_ID     = var.smus_domain_id
      MAX_ROWS           = "100"
      ACCOUNT_ID         = local.account_id
      # the vendored `context` service model (botocore_data/), so the Lambda's own boto3 can call it
      AWS_DATA_PATH      = "/var/task/botocore_data"
      CONTEXT_SSM_PREFIX = local.ctx ? var.context_ssm_prefix : ""
    }
  }
  depends_on = [aws_cloudwatch_log_group.tools, aws_iam_role_policy.tools, aws_iam_role_policy.ctx_tools]
}

# --- Lake Formation: the subscribed tables, restricted columns excluded -------------

resource "aws_lakeformation_permissions" "tools_db" {
  for_each    = local.databases
  principal   = aws_iam_role.tools.arn
  permissions = ["DESCRIBE"]
  database {
    name = each.value
  }
}

resource "aws_lakeformation_permissions" "tools_tables" {
  for_each    = local.tables
  principal   = aws_iam_role.tools.arn
  permissions = ["SELECT"]
  table_with_columns {
    database_name         = each.value.database
    name                  = each.value.table
    wildcard              = true
    excluded_column_names = each.value.excluded
  }
}

# --- the Lambda as a SMUS user, member of the consumer project (marketplace search) --

resource "awscc_datazone_user_profile" "tools" {
  count             = local.smus ? 1 : 0
  domain_identifier = var.smus_domain_id
  user_identifier   = aws_iam_role.tools.arn
  user_type         = "IAM_ROLE"
  status            = "ASSIGNED"
}

resource "awscc_datazone_project_membership" "tools" {
  count              = local.smus ? 1 : 0
  domain_identifier  = var.smus_domain_id
  project_identifier = var.smus_consumer_project_id
  designation        = "PROJECT_CONTRIBUTOR"
  member             = { user_identifier = awscc_datazone_user_profile.tools[0].user_profile_id }
}

# --- the Gateway -------------------------------------------------------------------------

data "aws_iam_policy_document" "gateway_trust" {
  statement {
    actions = ["sts:AssumeRole"]
    principals {
      type        = "Service"
      identifiers = ["bedrock-agentcore.amazonaws.com"]
    }
    condition {
      test     = "StringEquals"
      variable = "aws:SourceAccount"
      values   = [local.account_id]
    }
  }
}

resource "aws_iam_role" "gateway" {
  name               = "${var.name_prefix}-agentcore-gateway"
  assume_role_policy = data.aws_iam_policy_document.gateway_trust.json
}

resource "aws_iam_role_policy" "gateway" {
  role = aws_iam_role.gateway.id
  policy = jsonencode({
    Version   = "2012-10-17"
    Statement = [{ Effect = "Allow", Action = ["lambda:InvokeFunction"], Resource = [aws_lambda_function.tools.arn] }]
  })
}

resource "aws_bedrockagentcore_gateway" "this" {
  name            = "${var.name_prefix}-marketplace"
  description     = "The DataInsights data marketplace as MCP tools (semantic layer + governed SQL + NBA worklist)."
  role_arn        = aws_iam_role.gateway.arn
  protocol_type   = "MCP"
  authorizer_type = "AWS_IAM"
  exception_level = "DEBUG" # tool errors come back in full: this is a learning sandbox

  protocol_configuration {
    mcp {
      instructions = "Use describe_data_product before query_data_product. Join only on documented relationships; apply the as-of rule to bi-temporal tables."
      search_type  = var.semantic_tool_search ? "SEMANTIC" : null
    }
  }
  depends_on = [aws_iam_role_policy.gateway]
}

resource "aws_bedrockagentcore_gateway_target" "marketplace" {
  name               = "marketplace"
  gateway_identifier = aws_bedrockagentcore_gateway.this.gateway_id
  description        = "infra/lambda/marketplace_tools"

  credential_provider_configuration {
    gateway_iam_role {}
  }

  target_configuration {
    mcp {
      lambda {
        lambda_arn = aws_lambda_function.tools.arn
        tool_schema {
          dynamic "inline_payload" {
            for_each = local.tools
            content {
              name        = inline_payload.value.name
              description = inline_payload.value.description
              input_schema {
                type = "object"
                dynamic "property" {
                  for_each = inline_payload.value.properties
                  content {
                    name        = property.key
                    type        = property.value.type
                    description = property.value.description
                    required    = property.value.required
                  }
                }
              }
            }
          }
        }
      }
    }
  }
}

# --- Memory: short-term session memory to experiment with ------------------------

resource "aws_bedrockagentcore_memory" "this" {
  name                  = "${local.base}_sessions"
  description           = "Short-term session memory for copilot / concierge experiments. Holds conversation events, never lake data."
  event_expiry_duration = var.memory_event_expiry_days
}

# --- the NBA runtime may call the Gateway and use the Memory ------------------------

resource "aws_iam_role_policy" "runtime_uses_gateway_and_memory" {
  name = "gateway-and-memory"
  role = var.runtime_role_name
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      { Effect = "Allow", Action = ["bedrock-agentcore:InvokeGateway"], Resource = [aws_bedrockagentcore_gateway.this.gateway_arn] },
      { Effect = "Allow", Action = ["bedrock-agentcore:CreateEvent", "bedrock-agentcore:GetEvent", "bedrock-agentcore:ListEvents",
      "bedrock-agentcore:DeleteEvent", "bedrock-agentcore:ListSessions"], Resource = [aws_bedrockagentcore_memory.this.arn] },
    ]
  })
}

output "gateway_url" {
  value = aws_bedrockagentcore_gateway.this.gateway_url
}

output "gateway_id" {
  value = aws_bedrockagentcore_gateway.this.gateway_id
}

output "memory_id" {
  value = aws_bedrockagentcore_memory.this.id
}

output "tools_function" {
  value = aws_lambda_function.tools.function_name
}

output "readable_tables" {
  value = sort(keys(local.tables))
}
