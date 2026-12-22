output "workspaces" {
  value = { for k, w in tfe_workspace.stack : k => "https://app.terraform.io/app/${var.tfc_organization}/workspaces/${w.name}" }
}

output "platform_role_arn" {
  value       = aws_iam_role.github_platform.arn
  description = "GitHub repo variable AWS_PLATFORM_ROLE_ARN for .github/workflows/platform.yml."
}

output "github_settings" {
  description = "Paste into GitHub: Settings -> Secrets and variables -> Actions."
  value = {
    "vars.AWS_REGION"            = var.aws_region
    "vars.AWS_PLATFORM_ROLE_ARN" = aws_iam_role.github_platform.arn
    "vars.TFC_ORGANIZATION"      = var.tfc_organization
    "vars.DATAINSIGHTS_ENV"      = var.environment
    "secrets.TF_API_TOKEN"       = "an HCP Terraform user or team API token that can queue runs and edit variables in project ${var.tfc_project}"
  }
}

output "hcp_role_arns" {
  value = { for k, r in aws_iam_role.hcp : k => r.arn }
}
