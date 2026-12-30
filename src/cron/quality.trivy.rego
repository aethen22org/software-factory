# METADATA
# title: Do not enable privileged execution
# description: A privileged process can escape normal container isolation.
# custom:
#   id: FACTORY-YAML-001
#   severity: HIGH
#   input:
#     selector:
#       - type: yaml
package factory.yaml.privileged

import rego.v1

deny contains "Do not enable privileged execution" if {
    walk(input, [path, value])
    path[count(path) - 1] == "privileged"
    value == true
}
