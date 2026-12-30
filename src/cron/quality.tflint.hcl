plugin "aws" {
  enabled = true
  version = "0.50.0"
  source  = "github.com/terraform-linters/tflint-ruleset-aws"
}

# The gate sets TFLINT_OPA_POLICY_DIR to its own policy directory, not the target.
plugin "opa" {
  enabled = true
  version = "0.12.0"
  source  = "github.com/terraform-linters/tflint-ruleset-opa"
}

rule "aws_security_group_inline_rules" {
  enabled = true
}
