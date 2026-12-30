"""Loaded by the pinned Checkov YAML runner only, never by the factory runtime."""
from checkov.common.models.enums import CheckCategories, CheckResult
from checkov.yaml_doc.base_yaml_check import BaseYamlCheck
from checkov.yaml_doc.enums import BlockType


class PrivilegedExecution(BaseYamlCheck):
    def __init__(self):
        super().__init__(name='Do not enable privileged execution', id='CKV_FACTORY_1',
                         categories=[CheckCategories.GENERAL_SECURITY], supported_entities=['*'],
                         block_type=BlockType.DOCUMENT)

    def scan_entity_conf(self, conf, entity_type):
        stack = [conf]
        visited = set()
        while stack:
            item = stack.pop()
            if id(item) in visited:
                continue
            visited.add(id(item))
            if isinstance(item, dict):
                if item.get('privileged') is True:
                    return CheckResult.FAILED
                stack.extend(item.values())
            elif isinstance(item, list):
                stack.extend(item)
        return CheckResult.PASSED


check = PrivilegedExecution()
