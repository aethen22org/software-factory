package tflint

import rego.v1

# The AWS plugin's aws_security_group_inline_rules only proves an inline block exists,
# not that it is unrestricted. These policies assert the values themselves so a private
# CIDR never counts as an exposure finding, and each correction removes its own issue.
deny_public_ingress contains issue if {
	group := terraform.resources("aws_security_group", {"ingress": {"cidr_blocks": "any"}}, {})[_]
	block := group.config.ingress[_]
	cidrs := block.config.cidr_blocks.value
	cidr := cidrs[_]
	cidr == "0.0.0.0/0"
	issue := tflint.issue(sprintf("aws_security_group.%s: unrestricted ingress", [group.name]), block.config.cidr_blocks.range)
}

encrypted(bucket) if {
	schema := {"bucket": "expr", "rule": {"apply_server_side_encryption_by_default": {"sse_algorithm": "string"}}}
	config := terraform.resources("aws_s3_bucket_server_side_encryption_configuration", schema, {})[_]
	config.config.bucket.value == sprintf("aws_s3_bucket.%s.id", [bucket.name])
	algorithm := config.config.rule[_].config.apply_server_side_encryption_by_default[_].config.sse_algorithm.value
	algorithm in {"AES256", "aws:kms", "aws:kms:dsse"}
}

deny_unencrypted_bucket contains issue if {
	bucket := terraform.resources("aws_s3_bucket", {}, {})[_]
	not encrypted(bucket)
	issue := tflint.issue(sprintf("aws_s3_bucket.%s: missing explicit server-side encryption", [bucket.name]), bucket.decl_range)
}
