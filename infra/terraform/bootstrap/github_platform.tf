# GitHub Actions -> AWS, keyless: the role the one-click platform workflow
# (.github/workflows/platform.yml) uses for the steps Terraform cannot do:
# upload the synthetic data, run the Glue curation, publish and subscribe in
# the SMUS marketplace, push the agent image and smoke-test the agents.
#
# It lives in bootstrap (not in a stack) so it survives `platform down` and
# exists before the first `platform up`. Its permissions are scoped by the
# naming convention every stack follows (<project>-<environment>-...), not
# by resource ARNs, because those resources come and go with up/down.
# Applies themselves never use this role: they run in HCP Terraform as the
# hcp-terraform-*-apply role.

data "aws_caller_identity" "current" {}
data "aws_partition" "current" {}

locals {
  prefix = "${var.tfc_project}-${var.environment}"
  arn    = "arn:${data.aws_partition.current.partition}"
  acct   = data.aws_caller_identity.current.account_id
  region = var.aws_region
}

resource "aws_iam_openid_connect_provider" "github" {
  count          = var.create_github_oidc_provider ? 1 : 0
  url            = "https://token.actions.githubusercontent.com"
  client_id_list = ["sts.amazonaws.com"]
}

data "aws_iam_openid_connect_provider" "github" {
  count = var.create_github_oidc_provider ? 0 : 1
  url   = "https://token.actions.githubusercontent.com"
}

data "aws_iam_policy_document" "github_trust" {
  statement {
    actions = ["sts:AssumeRoleWithWebIdentity"]
    principals {
      type        = "Federated"
      identifiers = [var.create_github_oidc_provider ? aws_iam_openid_connect_provider.github[0].arn : data.aws_iam_openid_connect_provider.github[0].arn]
    }
    condition {
      test     = "StringEquals"
      variable = "token.actions.githubusercontent.com:aud"
      values   = ["sts.amazonaws.com"]
    }
    condition {
      test     = "StringEquals"
      variable = "token.actions.githubusercontent.com:sub"
      values   = ["repo:${var.github_repository}:ref:refs/heads/${var.vcs_branch}"]
    }
  }
}

resource "aws_iam_role" "github_platform" {
  name                 = "${local.prefix}-github-platform"
  assume_role_policy   = data.aws_iam_policy_document.github_trust.json
  max_session_duration = 7200
}

data "aws_iam_policy_document" "github_platform" {
  statement {
    sid       = "Discovery"
    actions   = ["ssm:GetParametersByPath", "ssm:GetParameter"]
    resources = ["${local.arn}:ssm:${local.region}:${local.acct}:parameter/${var.tfc_project}/${var.environment}/*"]
  }
  statement {
    sid       = "ProducerDropZoneAndArtifacts"
    actions   = ["s3:PutObject", "s3:GetObject", "s3:ListBucket"]
    resources = ["${local.arn}:s3:::${local.prefix}-*", "${local.arn}:s3:::${local.prefix}-*/*"]
  }
  statement {
    sid       = "LakeKey"
    actions   = ["kms:GenerateDataKey", "kms:Decrypt", "kms:Encrypt", "kms:DescribeKey"]
    resources = ["*"]
    condition {
      test     = "ForAnyValue:StringEquals"
      variable = "kms:ResourceAliases"
      values   = ["alias/${local.prefix}-lake"]
    }
  }
  statement {
    sid       = "Curation"
    actions   = ["glue:StartJobRun", "glue:GetJobRun", "glue:GetJobRuns"]
    resources = ["${local.arn}:glue:${local.region}:${local.acct}:job/${local.prefix}-*"]
  }
  statement {
    sid       = "CatalogRead"
    actions   = ["glue:GetDatabase", "glue:GetDatabases", "glue:GetTable", "glue:GetTables"]
    resources = ["*"]
  }
  statement {
    sid       = "Marketplace"
    actions   = ["datazone:*"]
    resources = ["*"]
  }
  statement {
    sid       = "MarketplaceGrants"
    actions   = ["lakeformation:GrantPermissions", "lakeformation:RevokePermissions", "lakeformation:ListPermissions", "lakeformation:GetDataLakeSettings"]
    resources = ["*"]
  }
  statement {
    sid       = "ManageAccessRole"
    actions   = ["iam:GetRole"]
    resources = ["${local.arn}:iam::${local.acct}:role/${local.prefix}-*"]
  }
  statement {
    sid       = "EcrToken"
    actions   = ["ecr:GetAuthorizationToken"]
    resources = ["*"]
  }
  statement {
    sid = "EcrPush"
    actions = ["ecr:BatchCheckLayerAvailability", "ecr:CompleteLayerUpload", "ecr:InitiateLayerUpload",
    "ecr:PutImage", "ecr:UploadLayerPart", "ecr:BatchGetImage", "ecr:DescribeImages"]
    resources = ["${local.arn}:ecr:${local.region}:${local.acct}:repository/${local.prefix}/*"]
  }
  # The `context` stage (datainsights.deploy.context_ctl). Terraform has no AWS Context
  # resource, so the workflow creates/deletes the connection + agent context itself.
  # Only effective once the 30-agents roles exist (enable_aws_context = true).
  statement {
    sid = "ContextLifecycle"
    actions = ["context:CreateConnection", "context:GetConnection", "context:ListConnections", "context:DeleteConnection",
      "context:CreateAgentContext", "context:GetAgentContext", "context:ListAgentContexts", "context:DeleteAgentContext",
      "context:TagResource", "context:SearchAgentContext", "context:TraverseAgentContext",
    "glue:GetCatalog", "glue:PutCatalogDiscovery", "glue:GetCatalogDiscovery"]
    resources = ["*"]
  }
  statement {
    sid       = "ContextPassIngestionRole"
    actions   = ["iam:PassRole"]
    resources = ["${local.arn}:iam::${local.acct}:role/${local.prefix}-context-ingestion"]
    condition {
      test     = "StringEquals"
      variable = "iam:PassedToService"
      values   = ["glue.amazonaws.com"]
    }
  }
  statement {
    sid       = "ContextPassDataAccessRole"
    actions   = ["iam:PassRole"]
    resources = ["${local.arn}:iam::${local.acct}:role/${local.prefix}-context-data-access"]
    condition {
      test     = "StringEquals"
      variable = "iam:PassedToService"
      values   = ["context.amazonaws.com"]
    }
  }
  statement {
    sid       = "ContextPointers"
    actions   = ["ssm:PutParameter", "ssm:DeleteParameter", "ssm:DeleteParameters", "ssm:AddTagsToResource"]
    resources = ["${local.arn}:ssm:${local.region}:${local.acct}:parameter/${var.tfc_project}/${var.environment}/context/*"]
  }
  statement {
    sid       = "SmokeTest"
    actions   = ["bedrock-agentcore:InvokeAgentRuntime", "bedrock-agentcore:InvokeGateway"]
    resources = ["${local.arn}:bedrock-agentcore:${local.region}:${local.acct}:*"]
  }
}

resource "aws_iam_role_policy" "github_platform" {
  role   = aws_iam_role.github_platform.id
  policy = data.aws_iam_policy_document.github_platform.json
}
