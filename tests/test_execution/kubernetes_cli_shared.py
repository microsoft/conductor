"""Shared files, routing and projected OCI sources across CLI boundaries."""

import json
from typing import Final

from tests.oci_handoff_fixture import publish_artifact, publish_composition
from tests.test_execution.kubernetes_cli import Case
from tests.test_execution.kubernetes_volumes import assert_workspace_inventory_empty

ROOT: Final = """workflow:
  name: shared
  entry_point: seed
  input:
    items: {type: array, required: false, default: [{id: reader}, {id: writer}]}
agents:
- name: seed
  type: script
  execution: {profile: regular}
  command: python
  args:
  - -c
  - |
    import os, pathlib
    assert os.getcwd() == '/workspace/main'
    assert 'name: shared' in pathlib.Path('flow.yaml').read_text()
    pathlib.Path('result.txt').write_text('first')
    os.mkdir('made')
    os.mkfifo('made/barrier')
  routes: [{to: child}]
- name: child
  type: workflow
  workflow: ./sub/flow.yaml
  routes: [{to: batch}]
for_each:
- name: batch
  type: for_each
  source: workflow.input.items
  as: item
  key_by: id
  agent:
    name: each
    type: workflow
    workflow: ./sub/pair.yaml
    input_mapping: {key: '{{ item.id }}'}
  routes: [{to: $end}]
output:
  proof: '{{ child.output.result }}-{{ batch.outputs.reader.key }}-{{ batch.outputs.writer.key }}'
"""

CHILD: Final = r"""workflow: {name: append, entry_point: extend}
agents:
- name: extend
  type: script
  execution: {profile: minimal}
  working_dir: made
  command: /usr/bin/mawk
  args:
  - -v
  - 'child={{ workflow.dir }}'
  - |
    BEGIN {
      if (child != "/workspace/main/sub") exit 10
      if ((getline line < (child "/flow.yaml")) != 1 || line !~ /name: append/) exit 11
      if ((getline text < "../result.txt") != 1 || text != "first") exit 12
      print "-second" >> "../result.txt"
      print "[bold]warning" > "/dev/stderr"
      print "{\"ok\":true}"
      exit 3
    }
  output: {ok: {type: boolean}}
  routes: [{to: accepted, when: 'exit_code == 3 and ok'}, {to: rejected}]
- {name: accepted, type: set, value: routed, routes: [{to: $end}]}
- {name: rejected, type: terminate, status: failed, reason: unexpected}
output: {result: '{{ accepted.output }}'}
"""

# A FIFO open cannot complete until both independent script processes are alive.
PAIR: Final = """workflow: {name: member, entry_point: meet, input: {key: {type: string}}}
agents:
- name: meet
  type: script
  timeout: 90
  execution: {profile: regular}
  command: python
  args:
  - -c
  - |
    import pathlib, sys
    key = sys.argv[1]
    with open('made/barrier', 'w' if key == 'writer' else 'r') as pipe:
        if key == 'writer':
            pipe.write(pathlib.Path('result.txt').read_text())
        else:
            assert pipe.read() == 'first-second\\n'
    print(key)
  - '{{ workflow.input.key }}'
  routes: [{to: $end}]
output: {key: '{{ meet.output.stdout | trim }}'}
"""


# Requirement: children share one mount; a routed 3 and an OCI child use their actual sources.
async def test_cli_shared(cli_case: Case) -> None:
    case = cli_case
    case.flow.write_text(ROOT)
    (case.flow.parent / "sub/flow.yaml").write_text(CHILD)
    (case.flow.parent / "sub/pair.yaml").write_text(PAIR)
    run = await case.start()
    assert "routed-reader-writer" in run.stdout
    result = run.event("script_completed", "extend")
    assert result["exit_code"] == 3 and result["stderr"] == "[bold]warning\n"
    assert result["stdout"] == '{"ok":true}\n'
    assert any(
        e["type"] == "route_taken" and e["from_agent"] == "extend" and e["to_agent"] == "accepted"
        for e in run.events
    )
    (created,) = run.rows("create")
    pods = run.rows("pod")
    assert {p[2] for p in pods} == {created[0]}
    regular = case.images.regular
    assert [p[3] for p in pods] == [
        case.images.runner,
        regular,
        case.images.minimal,
        regular,
        regular,
    ]
    assert [e[1] for e in run.rows("exec")] == ["stage", "run", "run", "run", "run"]
    await assert_workspace_inventory_empty(case.cluster)

    parent, leaf = "oci://registry.example/root:v1", "oci://registry.example/child:v1"
    root = publish_artifact(
        "root",
        authored_steps=(
            f"- {{name: step, type: workflow, workflow: '{leaf}', routes: [{{to: $end}}]}}"
        ),
        children=(leaf,),
    )
    child = publish_artifact(
        "nested",
        authored_steps="""- name: step
  type: script
  execution: {profile: regular}
  command: python
  args:
  - -c
  - |
    import json, pathlib, sys
    path = pathlib.Path(sys.argv[1])
    assert 'name: nested' in path.read_text()
    print(json.dumps(str(path)))
  - '{{ workflow.file }}'
  routes: [{to: $end}]
""",
    )
    source = publish_composition(parent, {parent: root, leaf: child})
    nested = await case.start(source.identity.pinned_ref)
    digest = child.pulled.manifest_digest.removeprefix("sha256:")
    completed = nested.event("script_completed", "step")
    assert completed["stdout"] == json.dumps(f"/workspace/oci/{digest}/main/start.yaml") + "\n"
    assert completed["exit_code"] == 0 and "root" in nested.stdout
    assert [e[1] for e in nested.rows("exec")] == ["stage", "run"]
    await assert_workspace_inventory_empty(case.cluster)
