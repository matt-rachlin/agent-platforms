#!/usr/bin/env python3
import json
from pathlib import Path

import yaml
from jsonschema import Draft202012Validator

root=Path(__file__).resolve().parents[1]
pairs=[
 ('schemas/skill-definition.schema.json','examples/skills/review.yaml'),
 ('schemas/skill-definition.schema.json','examples/skills/test.yaml'),
 ('schemas/hook-definition.schema.json','examples/hooks/workspace-trust-gate.yaml'),
 ('schemas/hook-definition.schema.json','examples/hooks/model-usage-recorder.yaml'),
 ('schemas/workspace-git-policy.schema.json','examples/git/default-workspace-git.yaml'),
 ('schemas/widget-manifest.schema.json','examples/widgets/tasks-widget.yaml'),
]
for schema_rel,example_rel in pairs:
    schema=json.loads((root/schema_rel).read_text())
    example=yaml.safe_load((root/example_rel).read_text())
    Draft202012Validator(schema).validate(example)
    print(f'PASS {example_rel}')
json.loads((root/'examples/widgets/default-workbench-layout.json').read_text())
print('PASS examples/widgets/default-workbench-layout.json')
