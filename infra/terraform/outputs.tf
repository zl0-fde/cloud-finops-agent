output "bucket_names" {
  description = "Raw, curated, audit, and query-result bucket names."
  value       = { for name, bucket in aws_s3_bucket.data : name => bucket.bucket }
}

output "athena_workgroup" {
  description = "Governed Athena workgroup name."
  value       = aws_athena_workgroup.finops.name
}

output "kms_key_arn" {
  description = "FinOps encryption key ARN."
  value       = aws_kms_key.finops.arn
}

output "workflow_log_group" {
  description = "Workflow log group name."
  value       = aws_cloudwatch_log_group.workflow.name
}
