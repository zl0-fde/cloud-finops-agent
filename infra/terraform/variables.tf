variable "aws_region" {
  description = "AWS region for the FinOps data boundary."
  type        = string
  default     = "us-east-1"
}

variable "name_prefix" {
  description = "Globally unique resource-name prefix."
  type        = string
}

variable "environment" {
  description = "Deployment environment."
  type        = string
  default     = "dev"

  validation {
    condition     = contains(["dev", "test", "prod"], var.environment)
    error_message = "environment must be dev, test, or prod"
  }
}

variable "athena_bytes_scanned_cutoff" {
  description = "Maximum bytes scanned by one governed Athena query."
  type        = number
  default     = 1073741824
}

variable "log_retention_days" {
  description = "CloudWatch workflow log retention."
  type        = number
  default     = 90
}
