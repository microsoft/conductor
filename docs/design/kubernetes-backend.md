# Run batch scripts on Kubernetes

Use this backend for `type: script`, not agents or direct MCP. The CLI stays
on your machine or CI runner. One root run shares one Conductor-created
PersistentVolumeClaim (PVC) across its Kubernetes steps, including child
workflows. Local and Docker steps can exchange JSON with them, not live files.

The lab below writes a file with Python and reads it in a **different Pod**
that has only `mawk` and its runtime libraries. Use a disposable, trusted
Linux kind cluster with a default filesystem storage class and enough space.
Keep the cluster, credentials, build directory and checkpoint private.

## Build the three images

Start in a clean checkout of the exact reviewed revision, with Bash, Python
3.12+, uv, Docker BuildKit and kind. Use a fresh daemon and a new cluster
named `batch-lab` (or change `LAB`); verify its identity before loading images.
Run these blocks in the same shell. The build needs network access; the
script installer doesn't download anything at run time.

```bash
set -euo pipefail
umask 077
LAB=batch-lab
D=$(mktemp -d)
CASE="$D/case"
ENV_FILE="$D/environment.yaml"
export CONDUCTOR_HOME="$D/home" TMPDIR="$D/tmp"
mkdir "$CASE" "$CONDUCTOR_HOME" "$TMPDIR" "$D/dist" "$D/context" "$D/steps"
git rev-parse HEAD
test -z "$(git status --porcelain --untracked-files=all)"
uv build --wheel --out-dir "$D/dist"
wheels=("$D"/dist/*.whl)
test "${#wheels[@]}" -eq 1
wheel=${wheels[0]}
test -s "$wheel" && test ! -L "$wheel" || exit 1
sha256sum "$wheel"
cp "$wheel" docker/kubernetes-runner/{Dockerfile,install.py} "$D/context/"
cp tests/test_execution/fixtures/kubernetes/Dockerfile "$D/steps/"
uv venv --python 3.12 "$D/cli"
uv pip install --python "$D/cli/bin/python" "$wheel[kubernetes]"
export PATH="$D/cli/bin:$PATH"
RUNNER=local/batch-lab:runner
REGULAR=local/batch-lab:regular
MINIMAL=local/batch-lab:minimal
docker build --pull=false -t "$RUNNER" "$D/context"
docker build --pull=false --target regular -t "$REGULAR" "$D/steps"
docker build --pull=false --target minimal -t "$MINIMAL" "$D/steps"
docker image inspect --format '{{.Id}} {{.Os}}/{{.Architecture}}' \
  "$RUNNER" "$REGULAR" "$MINIMAL"
```

Compare all three platforms with the workers. Check the installed Python
modules and the standalone entry point against the same wheel, from `/`
without a source mount:

```bash
python -I - "$wheel" <<'PY' | docker run --rm -i --network none -w / "$RUNNER" python -I -B -c '
import hashlib, json, pathlib, sys
import conductor.runner.workspace as workspace
root = pathlib.Path(workspace.__file__).parents[1]
def digest(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()
expected = json.load(sys.stdin)
actual = {p.relative_to(root.parent).as_posix(): digest(p) for p in root.rglob("*.py")}
if actual != expected or digest(pathlib.Path("/opt/conductor/script.py")) != expected["conductor/runner/script.py"]:
    sys.exit("Runner does not match the wheel")
print("Verified modules:", len(actual))
'
import hashlib, json, sys, zipfile
with zipfile.ZipFile(sys.argv[1]) as wheel:
    print(json.dumps({n: hashlib.sha256(wheel.read(n)).hexdigest()
                      for n in wheel.namelist() if n.startswith("conductor/") and n.endswith(".py")}))
PY
docker run --rm --network none "$MINIMAL" /usr/bin/mawk 'BEGIN { print "ready" }'
kind load docker-image "$RUNNER" "$REGULAR" "$MINIMAL" --name "$LAB"
```

Use fresh tags and check the actual Pod image IDs against the loaded images;
don't reuse cached tags across builds. Both service and script Pods require
Linux **amd64 or arm64**. On a mixed cluster supply multi-platform references
for **all three** images covering every eligible node, or use a homogeneous
pool with scheduling restricted by the operator. Conductor doesn't infer
architecture from a tag. Rebuild and check natively on each platform.

The [runner recipe](../../docker/kubernetes-runner/Dockerfile) pins
`python:3.12-slim@sha256:df5f432ededef71dda688441d1e57f631b2427541ac6cce5cf65da41745d3f76`
as the two-platform base and checks the compressed Astral
python-build-standalone archive **before** extraction. It accepts only these
mappings from Docker's `TARGETARCH` to the archive architecture and SHA-256;
any other architecture fails the build:

| `TARGETARCH` | Archive architecture | Archive SHA-256 |
| --- | --- | --- |
| `amd64` | `x86_64` | `a7b4b216a8d2dbe46adbd18abc51099b572d92d532dee3d82c2576f7378d5458` |
| `arm64` | `aarch64` | `b716d364a0e3e9fb58ae3cecbf2aec018f501ee2cde40106086ce2df0c5f15f9` |

Both assets are named
`cpython-3.12.16+20261215-<arch>-unknown-linux-musl-lto+static-full.tar.zst`
in release `20261215`. To update a pin, verify the release provenance and
independently compare both hashes. Update the release, filenames, both
hashes, version assertion and notices together; recheck the base index and
[fixture](../../tests/test_execution/fixtures/kubernetes/Dockerfile).
Review redistribution obligations for the wheel, base, CPython and linked
components including Berkeley DB, FreeType and musl. Preserve
`/opt/conductor/licenses/` including `PYTHON.json`, `NOTICE`, license texts,
musl copyright and source; verify corresponding source availability before
distribution. Repeat the module, relocation and real Pod checks.

## Configure access

Have the cluster administrator create a dedicated `conductor` namespace
and apply this `access.yaml` **only there**, using a separate administrator
context. The ServiceAccount represents the CLI, not a credential for scripts.

```yaml
apiVersion: v1
kind: ServiceAccount
metadata: {name: workspace, namespace: conductor}
automountServiceAccountToken: false
---
apiVersion: rbac.authorization.k8s.io/v1
kind: Role
metadata: {name: workspace, namespace: conductor}
rules:
  - apiGroups: [""]
    resources: ["pods"]
    verbs: ["create", "get", "list", "delete"]
  - apiGroups: [""]
    resources: ["pods/exec"]
    verbs: ["get", "create"]
  - apiGroups: [""]
    resources: ["persistentvolumeclaims"]
    verbs: ["create", "get", "patch", "delete"]
---
apiVersion: rbac.authorization.k8s.io/v1
kind: RoleBinding
metadata: {name: workspace, namespace: conductor}
roleRef: {apiGroup: rbac.authorization.k8s.io, kind: Role, name: workspace}
subjects:
  - {kind: ServiceAccount, name: workspace, namespace: conductor}
```

Require authenticated `GET /version`. Check effective grants, including
other bindings: no access to Secrets, Nodes, PVs or StorageClasses is needed.
Pod creation and exec are powerful namespace-wide permissions, not isolation
between tenants. Use trusted workloads and admission controls; neither Pod
type automounts a service account token. Exec targets a Pod by name, not an
atomic UID precondition. Do not rely on protection from a cluster administrator.

Obtain **one trusted kubeconfig file** for that limited identity with a named
`batch` context. Set `KUBECONFIG` to its absolute path; only an **unset**
variable falls back to `~/.kube/config`. No path lists, current-context
fallback, in-cluster discovery or `exec` credential plugins. Use HTTPS with
the correct server name and trusted CA (`certificate-authority` or
`certificate-authority-data`); never disable TLS verification. In GitLab CI,
use a protected file-type variable `KUBECONFIG`, not inline YAML. Keep it
outside the bundle, traces and artifacts. Check credential lifetime and
end-to-end WebSocket `v5.channel.k8s.io` support, including any proxy:
v4 cannot close stdin independently here. Neither a working REST call nor
`validate` proves exec works. Test your client/cluster combination, GitLab
proxy and storage driver separately.

## Pass a large file by path

Save as `$ENV_FILE` (literal image names, not shell variables):

```yaml
default: regular
kubernetes:
  context: batch
  namespace: conductor
  runner_image: local/batch-lab:runner
  workspace: {size: 1Gi, access_mode: ReadWriteOnce}
  run_as_user: 65532
  run_as_group: 65532
profiles:
  regular:
    backend: kubernetes
    kubernetes:
      image: local/batch-lab:regular
      resources:
        requests: {cpu: "100m", memory: 128Mi}
        limits: {cpu: "1", memory: 512Mi}
  minimal:
    backend: kubernetes
    kubernetes: {image: local/batch-lab:minimal}
```

Save as `$CASE/flow.yaml`. Only a path goes through JSON, not the million
rows. The second program gets a literal argument, not shell input.

```yaml
workflow:
  name: batch-lab
  entry_point: produce
  workspace: {persistence: on-failure}
  defaults: {restart: {mode: rerun}}
agents:
  - name: produce
    type: script
    execution: {profile: regular}
    command: python
    args:
      - -c
      - |
        import json
        from pathlib import Path
        path = Path.cwd() / "result.txt"
        with path.open("x") as out:
            for i in range(1000000):
                print(i, file=out)
        print(json.dumps({"path": str(path)}))
    output: {path: {type: string}}
    routes:
      - {when: "exit_code == 0", to: count}
      - {to: unexpected}
  - name: count
    type: script
    execution: {profile: minimal}
    command: /usr/bin/mawk
    args:
      - |
        END {
          print "counted rows" > "/dev/stderr"
          printf "{\"rows\":%d}\n", NR
          exit 3
        }
      - "{{ produce.output.path }}"
    output: {rows: {type: number}}
    routes:
      - {when: "exit_code == 3 and rows == 1000000", to: $end}
      - {to: unexpected}
  - name: unexpected
    type: terminate
    status: failed
    reason: Unexpected script result
    output_template: {error: "Unexpected script result"}
output:
  rows: "{{ count.output.rows }}"
```

```bash
conductor validate "$CASE/flow.yaml" --environment "$ENV_FILE"
conductor run "$CASE/flow.yaml" --environment "$ENV_FILE" --no-interactive
```

First check the report for the target, images and resources. This local
example validates without network access. For Kubernetes environments,
nested sources must be local or cached; an explicit GitHub registry root
may be fetched before validation. See [validation sources](../cli-reference.md#conductor-validate).
During the run have an independent observer record the PVC UID and Pod identities.
Expect `produce` to create `/workspace/main/result.txt`, `count` to emit
`{"rows":1000000}` with a separate stderr message, and the route for **3**
to finish successfully. Check the `script_completed` events, `route_taken`
and final count, not just the CLI exit code. Check that the Pods and PVC
actually disappear after success.

## Size and place the workload

- The service Pod stages the collected bundle on `/volume`. Script Pods
  mount only `tree` at `/workspace`. Budget PVC space for the staged archive
  **and** extracted files during upload, plus generated data. The CLI also
  needs temporary space. Files aren't copied back. See
  [workspace paths and retention](../workflow-syntax.md#workspace-lifecycle).
- Omit `storage_class` to let the cluster assign its default; no
  `storageClassName` is sent. Leave it omitted on resume. An explicit class
  must match. Use a filesystem provisioner supporting the requested mode.
  `ReadWriteOnce` pins subsequent Pods to the service Pod's node for that
  lease, including parallel work. Allow capacity there; resume can select
  again. `ReadWriteMany` removes that pin, not the need for real shared
  storage or coordination of concurrent writes. There is no automatic switch.
- The UID/GID pair applies to both Pod types, including init, with the group
  as `fsGroup` (`OnRootMismatch`). Check driver support and actual write
  permissions. Without the pair, image users must already be compatible.
  Don't assume an installer can repair ownership.
- Each attempt pays for scheduling, pulls and an init copy of the complete
  standalone Python tree and script to a fresh `emptyDir`. Init has no PVC.
  Allow node ephemeral space, inodes and **execution** from the read-only
  `/opt/conductor-exec` mount in the step container. The step image needs
  only its command and dependencies: no mandatory shell, tar, Python or
  Conductor. The private interpreter isn't added to `PATH`.
- The step container holds **all** stdin in memory before launching the
  child. Budget for it, the executor and the program; prefer file paths for
  large payloads. Profile CPU/memory settings apply only to that container.
  Check namespace quotas and defaults for service and init containers too.
  See [execution environments](../configuration.md#execution-environments).

## Rehearse a retained resume

For a **new** lab run insert these lines just inside `END {` in `count`
before the warning. Keep the rest of the workflow and environment unchanged.

```awk
if (NR == 1000000) {
  print "first pass" >> "result.txt"
  print "not JSON"
  exit 0
}
if (NR != 1000001 || $0 != "first pass") exit 2
NR -= 1
```

Run the same `validate` and `run` commands again (use the following guard
for the expected nonzero status in Bash):

```bash
conductor validate "$CASE/flow.yaml" --environment "$ENV_FILE"
if conductor run "$CASE/flow.yaml" --environment "$ENV_FILE" --no-interactive; then
  echo "Unexpected success" >&2
  exit 1
fi
```

Confirm the cause:
the first `count` appends one line but violates its declared JSON output,
despite exit 0. Check `script_failed`, the failure checkpoint and the
retained PVC. Save the **exact** path
reported for this run as `CHECKPOINT` (`$TMPDIR/conductor/checkpoints/`).
Keep the original working directory, inputs, environment file, bundle,
checkpoint and the **same persistent `CONDUCTOR_HOME`**, including claims.
Don't pick the latest JSON by filename.

After confirmed shutdown, expect `io.conductor.state: idle`, no consumer
Pods and the same PVC UID recorded in the checkpoint. If not, stop and use
the [incident procedure](#manual-recovery) first. For an ordinary idle
workspace, no patch is needed:

```bash
conductor resume --from "$CHECKPOINT" --environment "$ENV_FILE" --no-interactive
```

Check for verification of the **same UID**, no second `produce`, and a
second `count` reading the appended line and reporting the original million
data rows. Verification checks the directory and `/volume/.conductor-staged`
marker against the staging digest, not a fresh hash of edited files. A lost
marker after use is an error, not permission to upload again.

With confirmed cleanup, `on-failure` keeps the PVC on unexpected failure or
cancellation and removes it after success (also after intentional
`terminate` with `status: failed`). `durable` retains it even on success;
`ephemeral` uses a fresh workspace on resume. **Check cleanup separately**:
leftover Pods can still run and incur charges, and retained storage consumes
quota. Deleting a PVC doesn't guarantee physical erasure or end storage
charges; check the reclaim policy, backups and provider billing.

### Did the command run?

A missing command in the step image or a confirmed launch refusal is a
start error. A confirmed nonzero exit is data. If a publication could
have started but its result was lost, `outcome_unknown` means **the command
may have run**. Neither transport success nor stopping the Pod proves the
publication failed. No partial output is routed and Conductor doesn't
automatically replay the command. Check the destination by release ID
before retrying: a second publication could duplicate the first.

An explicit resume of a retained failure checkpoint with `restart.mode: rerun`
can start the interrupted step again from the beginning. Use `fail`
for non-idempotent work to refuse that resume. This check covers the
interrupted root step or its group members, not every nested step or a
periodic checkpoint at a clean boundary. There is no exactly-once guarantee.
Timeout and cancellation also can't roll back external effects. A step
timeout includes preparation; Pod readiness has a 300-second budget and
individual control requests at most 30 seconds. A quiet running child
doesn't have a 300-second lifetime limit. Set a step timeout if needed.

## Manual recovery

**Freeze all competing CLI sessions, CI retries and other writers first.**
Keep them excluded through recovery. Confirm old processes and containers
have stopped, including on unreachable nodes, and reconcile every pending
API request with the administrator. A timeout, dead PID, deletion timestamp,
empty list or current 404 alone proves none of this. If uncertain, preserve
the data and stop. No TTL takeover, forced deletion or bulk cleanup.

1. Verify the trusted context, HTTPS endpoint including proxy path, cluster
   identity and namespace against the original run. The target fingerprint
   can't distinguish different clusters behind identical connection settings.
   Confirm the original `run_id`, checkpoint trigger and `workspace.policy`.
   Inspect `$CONDUCTOR_HOME/workspaces/claims/<run_id>.json` privately if
   present. The local claim is **not** a distributed lock or the PVC owner.
2. **Create still in doubt?** `pending_kubernetes_create` in that claim or
   `workspace.kubernetes_create_unconfirmed: true` in a checkpoint blocks
   recovery. An earlier periodic checkpoint may predate the POST. Moving
   JSON to a different home loses the local protection. Never clear a flag,
   edit a checkpoint, resend the POST or adopt a matching name. Once the
   outcome, ownership and end of all requests are proven, preserve needed
   data and start a separate run with a new ID, or use a demonstrably newer
   confirmed checkpoint only if the original guards permit it.
3. **Already issued and staged?** Require `workspace.identities.kubernetes`
   with `lease_id` equal to `run_id`. Decode its `location` JSON string:
   require `v: 1`, `target` matching `workspace.kubernetes_target`,
   `namespace`, `pvc` matching `workspace.kubernetes_reservation`, and
   `uid`. No identity or missing/replaced PVC means **stop**. A reservation
   is only a lookup key. Match the retained incarnation, policy, storage
   request, access mode, class if specified, and original staging evidence.
4. On your own lab only, use the limited kubeconfig and `kubectl` for
   inspection. Set `PVC` to the verified name. Review the **complete**
   inventory, including unlabelled, completed and terminating Pods. Any
   reference or incomplete response blocks the change. Proceed only if
   the entire pipeline succeeds with `pipefail` enabled and prints `true`.

```bash
k() { kubectl --kubeconfig "$KUBECONFIG" --context batch -n conductor "$@"; }
k get pvc "$PVC" -o json > "$D/before.json"
k get pods -o json | jq -e --arg pvc "$PVC" '
  (.items | type == "array") and (.metadata | type == "object") and
  (.metadata | (has("continue") | not) or .continue == "") and all(.items[];
    (.spec | type == "object") and
    (.spec | (has("volumes") | not) or (.volumes | type == "array")) and
    all(.spec.volumes[]?; type == "object" and
      ((has("persistentVolumeClaim") | not) or
       (.persistentVolumeClaim.claimName | type == "string" and length > 0 and . != $pvc))))'
```

Inspect `before.json` privately. Require a Bound, non-deleting filesystem
claim labelled `io.conductor.managed=true`, `io.conductor.role=workspace`.
Match annotations `io.conductor.run_id`, `io.conductor.incarnation` and
`io.conductor.retention` to the checkpoint, `io.conductor.publication` to
`v1` and `io.conductor.staged` to the confirmed staged digest. Independently
confirm **the previous active generation** from trusted observations of that
attempt: `io.conductor.owner` must be its exact token, not just the value
found now. The checkpoint does not grant that token. If already idle, do
not patch. Preserve required files before a resume that may remove the PVC.

Only for this proven abandoned **active** workspace, set `EXPECTED_UID`
from the confirmed identity, `OLD_OWNER` from that independent record and
`RV` to the exact reviewed `metadata.resourceVersion` string. Do not log
these values. With tracing off, prepare a single JSON Patch using jq:

```bash
jq -en --arg uid "${EXPECTED_UID:?}" --arg owner "${OLD_OWNER:?}" --arg rv "${RV:?}" '
  [{"op":"test","path":"/metadata/uid","value":$uid},
   {"op":"test","path":"/metadata/resourceVersion","value":$rv},
   {"op":"test","path":"/metadata/annotations/io.conductor.owner","value":$owner},
   {"op":"test","path":"/metadata/annotations/io.conductor.state","value":"active"},
   {"op":"replace","path":"/metadata/annotations/io.conductor.state","value":"idle"}]
' > "$D/idle.json"
```

Review the patch and repeat the inventory check. Only with continued
exclusion and all checks still true, issue the **one** conditional change:

```bash
k patch pvc "$PVC" --type=json --patch-file "$D/idle.json" -o json > "$D/after.json"
```

On any error, conflict, failed test, lost reply or interruption, **stop**.
Never refresh the version and retry blindly. Reconcile from scratch.
Verify the response and a fresh GET: same UID, previous owner and staging
metadata, new resource version, state `idle`; repeat the Pod check. This
changes only the state annotation, not the files or owner. Only then follow
the [resume procedure](#rehearse-a-retained-resume) with the original
checkpoint and home. If verification fails, don't replace the volume,
recreate its marker or remove finalizers.
