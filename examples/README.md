# Test Mooncake Store draining with RBG

Run a rolling update and a scale-down against one Master and three Stores.
The test client writes data before each operation and checks every byte afterward.
It contributes no storage of its own, so the data must survive on the Stores.

## Before you start

- Use a test cluster with the RBG v1alpha2 CRDs and a controller that supports
  [RoleInstance lifecycle hooks](https://github.com/sgl-project/rbg/pull/633)
  and `ClusterEngineRuntimeProfile` injection with `extraPatches`.
- Check that the namespace `mooncake-e2e` and cluster-scoped profile
  `mooncake-runtime-v0-1-0` are unused. You need permission to create both.

| Manifest | What it creates |
| --- | --- |
| [01-rbac.yaml](01-rbac.yaml) | A ServiceAccount, Role and RoleBinding for reading and patching RoleInstances |
| [02-events.yaml](02-events.yaml) | A ConfigMap that maps lifecycle signals to runtime callbacks |
| [03-runtime-profile.yaml](03-runtime-profile.yaml) | The runtime sidecar and its events volume |
| [04-mooncake-service.yaml](04-mooncake-service.yaml) | The RoleBasedGroup with a Master and three Stateful Stores |
| [05-client.yaml](05-client.yaml) | A client Pod and the `/test/kv.py` script in a ConfigMap |

## 1. Deploy and check the hooks

Only the Store role references the profile. It supplies the Master admin URL
through `extraPatches` and declares the lifecycle signals alongside `engineRuntimes`.

```bash
kubectl apply -f .
kubectl -n mooncake-e2e wait --for=condition=Ready \
  rbg/mooncake-service pod/mooncake-client --timeout=10m
kubectl -n mooncake-e2e get pods \
  -o custom-columns='NAME:.metadata.name,UID:.metadata.uid,CONTAINERS:.spec.containers[*].name'
kubectl -n mooncake-e2e get roleinstances -l rbg.workloads.x-k8s.io/role-name=mooncake-store \
  -o custom-columns='NAME:.metadata.name,UPDATE:.spec.lifecycle.preUpdate.signalLabels,DELETE:.spec.lifecycle.preDelete.signalLabels,READY:.spec.lifecycle.postReady.signalLabels,FINALIZERS:.metadata.finalizers'
```

**Check all three Store Pods and RoleInstances before continuing.** Each Store
Pod must have both `mooncake` and `mooncake-runtime`. Record the Pod UIDs.
Each Store RoleInstance must have the `rbg.workloads.x-k8s.io/role-instance-pre-delete`
finalizer and all three hooks below in `spec.lifecycle`. An older controller can
accept the YAML without installing the hooks.

| Hook | Signal on the RoleInstance | Runtime action |
| --- | --- | --- |
| `postReady` | `mooncake.runtime/segment=verify` | Check that the Store registered healthy segments with the Master. |
| `preUpdate` | `mooncake.runtime/store=drain` | Move data to healthy Stores before replacement. |
| `preDelete` | `mooncake.runtime/store=drain` | Drain before removal. An already drained Store skips the second migration. |

Watch the RoleInstances and runtime logs in two separate terminals during both
tests. Restart the log command after the rollout to follow the new Pods.

```bash
kubectl -n mooncake-e2e get roleinstances -w \
  -L rbg.workloads.x-k8s.io/role-instance-hook-state,mooncake.runtime/store,mooncake.runtime/segment
```

```bash
kubectl -n mooncake-e2e logs -f -l rbg.workloads.x-k8s.io/role-name=mooncake-store \
  -c mooncake-runtime --prefix --tail=20
```

Signal labels appear only while a hook is pending. Wait for the initial
`postReady` signals to clear before writing data. If a signal persists, check
the corresponding Store's logs and the health of the other Stores.
Manually clearing a signal would bypass the check.

## 2. Roll the Stores one at a time

Write 60 keys of 4 MiB each. The last argument checks the number of healthy
Store segments. Continue only after `put rollout 60/60 verified`.

```bash
kubectl -n mooncake-e2e exec mooncake-client -- python3 /test/kv.py put rollout 3
```

Change the Store Pod template to trigger a `RecreatePod` rollout. The patch
checks the role name before changing the second role.

```bash
kubectl -n mooncake-e2e patch rbg mooncake-service --type=json -p='[
  {"op":"test","path":"/spec/roles/1/name","value":"mooncake-store"},
  {"op":"add","path":"/spec/roles/1/standalonePattern/template/spec/containers/0/env/-","value":{"name":"E2E_REVISION","value":"2"}}
]'
```

Watch for `PreUpdate` and `drain completed` before each replacement. A subsequent
`PreDelete` may log `store already drained`. Repeat this command until all three
Pods have new UIDs, revision `2` and both containers ready.

```bash
kubectl -n mooncake-e2e get pods -l rbg.workloads.x-k8s.io/role-name=mooncake-store \
  -o custom-columns='NAME:.metadata.name,UID:.metadata.uid,READY:.status.containerStatuses[*].ready,REV:.spec.containers[0].env[?(@.name=="E2E_REVISION")].value'
```

Once the new Stores have cleared their `postReady` signals, verify the original
batch. Expect `verify rollout 60/60 verified`.

```bash
kubectl -n mooncake-e2e exec mooncake-client -- python3 /test/kv.py verify rollout 3
```

## 3. Scale down from three Stores to two

Write a second batch. After `put scale 60/60 verified`, reduce the replica count.

```bash
kubectl -n mooncake-e2e exec mooncake-client -- python3 /test/kv.py put scale 3
```

```bash
kubectl -n mooncake-e2e patch rbg mooncake-service --type=json -p='[
  {"op":"test","path":"/spec/roles/1/name","value":"mooncake-store"},
  {"op":"replace","path":"/spec/roles/1/replicas","value":2}
]'
kubectl -n mooncake-e2e wait --for=delete pod/mooncake-service-mooncake-store-2 --timeout=15m
```

Confirm that `PreDelete` triggered a drain and the runtime cleared the signal
before the Pod disappeared. Both reads must report `60/60 verified` with two
healthy Store segments.

```bash
kubectl -n mooncake-e2e exec mooncake-client -- python3 /test/kv.py verify rollout 2
kubectl -n mooncake-e2e exec mooncake-client -- python3 /test/kv.py verify scale 2
```

## 4. Clean up the test

After the checks, discard the test data. The last Store has no drain target,
so remove the test hooks while the controller and runtime are still available.

```bash
kubectl -n mooncake-e2e patch rbg mooncake-service --type=json -p='[
  {"op":"test","path":"/spec/roles/1/name","value":"mooncake-store"},
  {"op":"remove","path":"/spec/roles/1/lifecycle"}
]'
kubectl -n mooncake-e2e get roleinstances -l rbg.workloads.x-k8s.io/role-name=mooncake-store \
  -o custom-columns='NAME:.metadata.name,FINALIZERS:.metadata.finalizers'
```

Wait until the pre-delete finalizer is gone from every Store RoleInstance.
Then delete the dedicated test namespace and the cluster-scoped profile.

```bash
kubectl delete ns mooncake-e2e
kubectl delete -f 03-runtime-profile.yaml
```
