output "agent_runtime_arn" {
  value = module.agent.runtime_arn
}

output "insights_bucket" {
  value = module.agent.insights_bucket
}

output "ledger_table" {
  value = module.agent.ledger_table
}

output "guardrail" {
  value = module.agent.guardrail
}

output "invoke_book_run" {
  value = "python -m datainsights.deploy.invoke_agent --action book"
}

output "gateway_url" {
  value = module.gateway.gateway_url
}

output "memory_id" {
  value = module.gateway.memory_id
}

output "gateway_readable_tables" {
  value = module.gateway.readable_tables
}
