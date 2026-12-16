# Mooncake 排水（Drain）PoC 测试报告

测试日期：2026-12-16

## 1. 测试目标与背景

本 PoC 在 Kubernetes 集群上使用 RBG（RoleBasedGroup）部署 Mooncake Transfer Engine 服务（1 Master + 3 Store），验证两个核心运维场景：

1. **滚动更新（Rolling Update）**：通过 `rolloutStrategy.rollingUpdate.partition` 控制更新进度，每次只更新一个 Store。更新前先对该 Store 的 segment 执行排水（drain），将数据迁移到其余 Store，排水成功后再更新该实例。
2. **指定实例缩容（Selective Scale-Down）**：先对一个 Store 的 segment 排水，确认数据迁移完成后，通过 `excluded-ordinals` 注解指定删除该实例完成缩容。

每个阶段都通过 Mooncake 客户端读取全部测试 key，验证数据在排水/更新/缩容后仍然完整可读。

## 2. 测试环境

集群：`~/.kube/release.config`

节点与容量（`kubectl get nodes -o wide`）：

| 节点 | CPU 可分配 | 内存可分配 | 说明 |
| --- | --- | --- | --- |
| node-1 | 4 | ~14.7Gi | CPU-only |
| node-3 | 4 | ~14.7Gi | CPU-only |
| node-2 | 4 | ~14.7Gi | CPU-only |
| node-4 | 4 | ~14.7Gi | CPU-only |

RBG 环境：

- RBG 控制器：`rbgs-system` 命名空间，版本 `v0.9.0-1783856b`
- CRD：`rolebasedgroups.workloads.x-k8s.io`（v1alpha1 / v1alpha2）

集群初始状态：除 RBG 系统组件外无其它工作负载。

## 3. 部署清单

由于测试集群为 CPU-only 且单节点约 4C/14.7Gi，本 PoC 对最佳实践 YAML 做了如下缩减：

- `MOONCAKE_GLOBAL_SEGMENT_SIZE`：2GB（原 30GB）
- Store 资源：requests/limits 1 CPU / 4Gi 内存
- Master 资源：requests 1 CPU / 1Gi，limits 2 CPU / 2Gi
- 镜像：`lmsysorg/sglang:v0.5.9`

清单文件见 `assets/mooncake-service.yaml`，关键内容：

- Role `mooncake-master`：1 副本，rpc 50051、metadata 8080、metrics 9003
- Role `mooncake-store`：3 副本，port 8088，`role-instance-pattern: Stateful`
- 两个角色通过 RBG dependencies 约束（Store 依赖 Master）

## 4. 部署过程

### 4.1 部署命令

```bash
export KUBECONFIG=~/.kube/release.config
kubectl create namespace mooncake-poc
kubectl apply -f assets/mooncake-service.yaml
```

### 4.2 部署状态（16:08）

```text
NAME                                                 READY   PROGRESSING              AGE
rolebasedgroup.workloads.x-k8s.io/mooncake-service   False   WaitingForDependencies   3m43s

NAME                                     READY   STATUS              RESTARTS   AGE     IP       NODE                      NOMINATED NODE   READINESS GATES
pod/mooncake-service-mooncake-master-0   0/1     ContainerCreating   0          3m43s   <none>   node-2   <none>           1/2
```

说明：Master Pod 处于镜像拉取阶段（`lmsysorg/sglang:v0.5.9` 约 10–20GB，拉取耗时较长）；`WaitingForDependencies` 是 RBG 等待 Store 角色 Ready 的正常中间态。已启动 `kubectl wait --for=jsonpath='{.status.ready}'=true rbg/mooncake-service -n mooncake-poc --timeout=20m` 后台等待。

### 4.3 镜像选择调整（重要）

首次部署使用最佳实践中的 `lmsysorg/sglang:v0.5.9`（镜像约 17.6GB）。Pod 内检查发现其内置 Mooncake 版本为 **0.3.9**：

```text
$ kubectl exec mooncake-service-mooncake-store-2 -c mooncake -- python3 -c "import importlib.metadata as im; print(im.version('mooncake-transfer-engine'))"
mooncake-transfer-engine 0.3.9
```

该版本 Master 的 metrics/admin HTTP 服务（9003 端口）**不提供排水 API**（`/api/v1/drain_jobs`、`/get_segments_detail` 均返回 404）。而排水手册对应的 API 在 Mooncake v0.3.14 文档中定义。因此改用 Mooncake 官方镜像：

```text
kvcacheai/mooncake:0.3.14   （110MB，2026-11-03 构建）
```

镜像内容验证（临时 Pod `mooncake-image-check`）：

- `mooncake_master`（含 `--metrics_port`/`--metrics_host`，metrics/admin HTTP 服务）
- `python3 -m mooncake.mooncake_store_service`（Store 服务）
- `mooncake.store.MooncakeDistributedStore`（Python 客户端）

随后删除原 RBG，将两个角色的镜像改为 `kvcacheai/mooncake:0.3.14` 后重新部署。

### 4.4 最终部署状态（16:37）

```text
NAME               READY   PROGRESSING   AGE
mooncake-service   True    Converged     3m43s

NAME                                     READY   STATUS    RESTARTS   AGE     IP               NODE
pod/mooncake-service-mooncake-master-0   1/1     Running   0          3m43s   10.0.0.6     node-2
pod/mooncake-service-mooncake-store-0    1/1     Running   0          3m30s   10.0.0.7   node-3
pod/mooncake-service-mooncake-store-1    1/1     Running   0          3m30s   10.0.0.8     node-2
pod/mooncake-service-mooncake-store-2    1/1     Running   0          3m30s   10.0.0.9     node-4
```

RBG status：

- Ready=True（`AllRolesReady`），Converged
- `mooncake-master`: readyReplicas 1/1
- `mooncake-store`: readyReplicas 3/3

Master 日志确认 3 个 Store 客户端注册，总容量 6.00 GB（3 × 2GB segment）：

```text
I1216 08:40:26.184170 28 master_admin_service.cpp:315] Master Admin Metrics: role=leader, state=serving,
service_ready=true, master={Mem Storage: 0 B / 6.00 GB (0.0%) | ... | Clients: 3 | ...}
```

### 4.5 Master 管理/排水 API 验证

镜像内无 curl，改用 Python urllib。`get_segments_detail` 在 Master 的 **metrics/admin 端口 9003** 上：

```text
http://s-mooncake-service-mooncake-master:9003/get_segments_detail
→ {"total_segments":3,"segments":[
  {"segment_name":"10.0.0.7:13158","status":"OK","allocator_used_bytes":0,"allocator_capacity_bytes":2147483648,...},
  {"segment_name":"10.0.0.9:13697","status":"OK",...},
  {"segment_name":"10.0.0.8:12312","status":"OK",...}]}
```

要点：**Segment 名即 `PodIP:TransferEnginePort`**，因此可以用 Pod IP 前缀定位某个 Store 的 Segment。

Segment 状态查询接口验证：

```text
GET /api/v1/segments/status?segment=10.0.0.7:13158
→ {"success":true,"segment":"10.0.0.7:13158","status":1,"status_name":"OK","error_code":0,"error_message":""}
```

## 5. 数据上传

### 5.1 客户端方式与执行命令

创建独立客户端 Pod（`mooncake-client`，同镜像）：

```bash
export KUBECONFIG=~/.kube/release.config
kubectl run mooncake-client -n mooncake-poc --restart=Never \
  --image=kvcacheai/mooncake:0.3.14 --command -- sleep 3600
kubectl wait --for=condition=Ready pod/mooncake-client -n mooncake-poc --timeout=5m
```

上传测试脚本（脚本本体见 `assets/mooncake_client_test.py`；`put` 生成 60 个 key、每个 4MB，SHA256 写入 manifest；`verify` 按 manifest 逐 key get 并比对）：

```bash
kubectl cp mooncake_client_test.py mooncake-poc/mooncake-client:/tmp/mooncake_client_test.py
```

脚本使用的 Python 绑定为 `mooncake.store.MooncakeDistributedStore`：

```python
store = MooncakeDistributedStore()
# 纯客户端：global_segment_size=0（不对外提供服务），local_buffer_size=64MB（put/get 传输缓冲）
store.setup(pod_ip, "http://s-mooncake-service-mooncake-master:8080/metadata",
            0, 64*1024*1024, "tcp", "", "s-mooncake-service-mooncake-master:50051")
store.put(key, payload)   # rc=0 成功
store.get(key)            # 返回 bytes
```

注意：`local_buffer_size=0` 时 put 返回 -600（Failed to allocate buffer），必须给客户端配置本地缓冲。

上传数据的执行命令：

```bash
kubectl exec mooncake-client -n mooncake-poc -- \
  python3 /tmp/mooncake_client_test.py put 60 4096
```

### 5.2 上传结果（16:41）

上传 **60 个 key（`poc/key-0000` ~ `poc/key-0059`），每个 4MB，共 240MB**，每个 key 的 SHA256 记录在客户端 Pod 的 `/tmp/mooncake-poc-manifest.json` 中。

```text
PUT_DONE count=60 size_kb=4096
```

上传后各 Segment 使用量：

| Store Pod | Segment | 状态 | used | 容量 |
| --- | --- | --- | --- | --- |
| store-0 | 10.0.0.7:13158 | OK | 100663296 (96MiB) | 2147483648 (2GiB) |
| store-2 | 10.0.0.9:13697 | OK | 79691776 (76MiB) | 2147483648 |
| store-1 | 10.0.0.8:12312 | OK | 71303168 (68MiB) | 2147483648 |

合计 240MiB，数据分布均衡，每个 Store 都持有数据。

查看分布的执行命令：

```bash
kubectl exec mooncake-client -n mooncake-poc -- python3 -c "
import urllib.request, json
for s in json.load(urllib.request.urlopen('http://s-mooncake-service-mooncake-master:9003/get_segments_detail', timeout=5))['segments']:
    print(s['segment_name'], 'status=', s['status'], 'used=', s['allocator_used_bytes'], 'capacity=', s['allocator_capacity_bytes'])
"
```

### 5.3 基线数据校验

执行命令：

```bash
kubectl exec mooncake-client -n mooncake-poc -- \
  python3 /tmp/mooncake_client_test.py verify 60 4096
```

```text
VERIFY_DONE total=60 ok=60
```

60/60 全部通过 SHA256 校验，作为后续排水/更新/缩容的比对基线。

## 6. 场景一：partition 控制的滚动更新（先排水、后更新）

### 6.1 更新策略与镜像

对 `mooncake-store` 角色配置：

```yaml
rolloutStrategy:
  type: RollingUpdate
  rollingUpdate:
    type: RecreatePod
    partition: 2          # 依次 2 → 1 → 0
    maxUnavailable: 1
    maxSurge: 0
```

镜像变更：`kvcacheai/mooncake:0.3.14` → `kvcacheai/mooncake:latest`（同一镜像内容、不同 tag，用于验证更新机制）。

partition 语义：对于 3 副本（有序成员 0/1/2），`partition=2` 时仅成员 2 可更新，`partition=1` 时成员 1、2 可更新，`partition=0` 时全部可更新。因此按 2 → 1 → 0 的顺序推进，每次只有一个新的 Store 被更新。

### 6.2 第 1 轮：排水并更新 store-2（16:43–16:46）

**排水前状态**：

| Store | Segment | 状态 | used |
| --- | --- | --- | --- |
| store-0 | 10.0.0.7:13158 | OK | 96MiB |
| store-1 | 10.0.0.8:12312 | OK | 68MiB |
| store-2 | 10.0.0.9:13697 | OK | 76MiB |

**创建排水任务**（源 store-2，目标 store-0/store-1）：

```json
POST /api/v1/drain_jobs
{"segments": ["10.0.0.9:13697"],
 "target_segments": ["10.0.0.7:13158", "10.0.0.8:12312"],
 "max_concurrency": 4}
→ {"success": true, "job_id": "13565434025522790892-15327354765582784909", "status": "CREATED"}
```

**排水进度**（约 5 秒完成）：

```text
[poll 0] status=RUNNING,  succeeded_units=8,  active_units=4, migrated_bytes=33554432
[poll 1] status=SUCCEEDED, succeeded_units=19, active_units=0, migrated_bytes=79691776
→ "Drain job finished successfully"
```

**排水后状态**：

| Store | Segment | 状态 | used |
| --- | --- | --- | --- |
| store-0 | 10.0.0.7:13158 | OK | 124MiB（96→124） |
| store-1 | 10.0.0.8:12312 | OK | 116MiB（68→116） |
| store-2 | 10.0.0.9:13697 | **DRAINED** | **0**（allocator 容量已释放为 0） |

store-2 的 76MiB 数据全部迁移到 store-0/store-1，集群总数据量保持 240MiB。

**排水后数据校验**：`VERIFY_DONE total=60 ok=60`。

**更新 store-2**（`partition=2` + 新镜像一次提交）：

```bash
kubectl patch rbg mooncake-service -n mooncake-poc --type=json -p='[
  {"op":"test","path":"/spec/roles/1/name","value":"mooncake-store"},
  {"op":"add","path":"/spec/roles/1/rolloutStrategy","value":{"type":"RollingUpdate","rollingUpdate":{"type":"RecreatePod","partition":2,"maxUnavailable":1,"maxSurge":0}}},
  {"op":"replace","path":"/spec/roles/1/standalonePattern/template/spec/containers/0/image","value":"kvcacheai/mooncake:latest"}
]'
```

结果（16:46:29）：

```text
NAME                                UID                                  IMAGE                       STARTED
store-0   ea26b4bf-…  kvcacheai/mooncake:0.3.14   08:36:49Z   ← 未更新（partition 保护）
store-1   6811ed1d-…  kvcacheai/mooncake:0.3.14   08:36:49Z   ← 未更新（partition 保护）
store-2   11febfb5-…  kvcacheai/mooncake:latest   08:46:17Z   ← 已重建
RBG: READY=True, PROGRESSING=Converged
```

仅 store-2 被重建（UID 变化），store-0/store-1 的 Pod 完全未动（UID、启动时间不变），证明 partition 生效。

store-2 重启后：旧 DRAINED Segment（`10.0.0.9:13697`）自动注销，新 Segment `10.0.0.9:13145` 注册（状态 OK，used=0）。**数据校验 60/60**。

### 6.3 第 2 轮：排水并更新 store-1（16:46:45–16:47:20）

排水 store-1（源 `10.0.0.8:12312`，目标 store-0 与**已更新的** store-2 `10.0.0.9:13145`）：

```text
[poll 0] RUNNING,  succeeded_units=12, migrated_bytes=50331648
[poll 1] RUNNING,  succeeded_units=24, migrated_bytes=100663296
[poll 2] SUCCEEDED, succeeded_units=29, migrated_bytes=121634816（约 9 秒完成）
源 Segment 状态 → DRAINED, used=0
```

排水后数据校验 60/60。随后将 `partition` 从 2 降为 1：

```text
store-1   ccbed365-…  kvcacheai/mooncake:latest   08:47:08Z   ← 已重建
store-0   ea26b4bf-…  kvcacheai/mooncake:0.3.14   08:36:49Z   ← 未更新
RBG: READY=True, PROGRESSING=Converged
```

新 Segment `10.0.0.8:12926` 注册，**数据校验 60/60**。

### 6.4 第 3 轮：排水并更新 store-0（16:47:35–16:48:14）

排水最后一个旧实例 store-0（源 `10.0.0.7:13158`，目标已更新的 store-1/store-2）：

```text
[poll 0] RUNNING, blocked_units=31（初始等待）
[poll 3] SUCCEEDED, succeeded_units=31, migrated_bytes=130023424（约 12 秒完成）
源 Segment 状态 → DRAINED, used=0
```

排水后数据校验 60/60。将 `partition` 降为 0，更新 store-0：

```text
store-0   51088b20-…  kvcacheai/mooncake:latest   08:48:01Z
store-1   ccbed365-…  kvcacheai/mooncake:latest   08:47:08Z
store-2   11febfb5-…  kvcacheai/mooncake:latest   08:46:17Z
RBG: READY=True, PROGRESSING=Converged
```

### 6.5 滚动更新最终结果

```text
10.0.0.7:13413 status= OK used=          0 (2GiB)   ← store-0 新 Segment
10.0.0.8:12926  status= OK used= 130023424 (2GiB)   ← store-1
10.0.0.9:13145  status= OK used= 121634816 (2GiB)   ← store-2

VERIFY_DONE total=60 ok=60
```

**结论**：

1. `partition` 精确控制了每次仅更新一个 Store，未更新实例的 Pod 完全不受影响（UID 不变）。
2. 排水任务在 5–12 秒内完成（每轮 76–124MiB 数据，TCP 传输），`SUCCEEDED` 后源 Segment 变为 `DRAINED` 且 used=0。
3. 三轮「排水 → 更新 → 重启」全过程中，60 个测试对象全部通过 SHA256 校验，**零数据丢失**。
4. Store 重启后自动重新分配并注册新 Segment，无需人工干预或数据回灌。

## 7. 场景二：先排水、再指定实例缩容（excluded-ordinals）

### 7.1 缩容前状态

滚动更新完成后（3 Store，镜像 latest），数据分布：

| Store | Segment | 状态 | used |
| --- | --- | --- | --- |
| store-0 | 10.0.0.7:13413 | OK | 0 |
| store-1 | 10.0.0.8:12926 | OK | 124MiB |
| store-2 | 10.0.0.9:13145 | OK | 116MiB |

### 7.2 排水目标实例 store-2（16:48:54–16:49:03）

缩容目标为 store-2，先将其 116MiB 数据排水到 store-0/store-1：

```text
POST /api/v1/drain_jobs
{"segments": ["10.0.0.9:13145"],
 "target_segments": ["10.0.0.7:13413", "10.0.0.8:12926"],
 "max_concurrency": 4}

[poll 0] RUNNING,  succeeded_units=12, migrated_bytes=50331648
[poll 1] RUNNING,  succeeded_units=24, migrated_bytes=100663296
[poll 2] SUCCEEDED, succeeded_units=29, migrated_bytes=121634816（约 9 秒）
```

排水后：

| Store | Segment | 状态 | used |
| --- | --- | --- | --- |
| store-0 | 10.0.0.7:13413 | OK | 116MiB（0→116） |
| store-1 | 10.0.0.8:12926 | OK | 124MiB |
| store-2 | 10.0.0.9:13145 | **DRAINED** | **0** |

数据校验：`VERIFY_DONE total=60 ok=60`。

### 7.3 指定缩容 store-2（16:50:16）

按最佳实践要求，**replicas 与 excluded-ordinals 必须在同一次编辑中提交**，否则普通缩容不保证删除的是排水过的实例：

```bash
kubectl patch rbg mooncake-service -n mooncake-poc --type=json -p='[
  {"op":"test","path":"/spec/roles/1/name","value":"mooncake-store"},
  {"op":"add","path":"/spec/roles/1/annotations/rbg.workloads.x-k8s.io~1excluded-ordinals","value":"2"},
  {"op":"replace","path":"/spec/roles/1/replicas","value":2}
]'
```

> 注意：注解 key `rbg.workloads.x-k8s.io/excluded-ordinals` 含 `/`，JSON Patch 路径中必须转义为 `~1`。未转义时 API 返回 `the server rejected our request due to an error in our request`。

结果（约 4 秒后 store-2 Pod 被删除）：

```text
=== RoleInstanceSet ===
spec.replicas: 2
annotations: {"rbg.workloads.x-k8s.io/excluded-ordinals":"2",
              "rbg.workloads.x-k8s.io/role-instance-pattern":"Stateful",
              "rbg.workloads.x-k8s.io/role-size":"2"}

=== RoleInstance / Pod ===
mooncake-service-mooncake-store-0   True   Running   10.0.0.7   latest   ← UID 51088b20 不变
mooncake-service-mooncake-store-1   True   Running   10.0.0.8    latest   ← UID ccbed365 不变
mooncake-service-mooncake-store-2   （已删除）

RBG: READY=True, PROGRESSING=Converged
```

验证要点：

1. **只删除了被排除的 ordinal 2**；store-0/store-1 的 Pod UID 与缩容前完全一致（未被重建）。
2. RoleInstanceSet 的目标成员已提交（replicas=2 且带 excluded-ordinals 注解）。本集群控制器版本将已提交的排除信息直接体现在 `rbg.workloads.x-k8s.io/excluded-ordinals` 注解上；最佳实践文档中描述的 `committed-skip-ordinals` 字段未出现在该版本中，属文档与版本差异，不影响功能。

### 7.4 缩容后数据校验

store-2 进程退出时自动执行 `store.close()` 并卸载 Segment，Master 中旧 Segment 消失：

```text
10.0.0.7:13413 status= OK used= 121634816 (2GiB)   ← store-0
10.0.0.8:12926  status= OK used= 130023424 (2GiB)   ← store-1
（store-2 的 DRAINED Segment 已注销）

VERIFY_DONE total=60 ok=60
```

**结论**：先排水再排除缩容的方式下，被删除实例不持有任何数据，剩余 2 个 Store 承载全部 240MiB 数据，60 个 key 全部通过校验，**零数据丢失**。

## 8. 总结与结论

| 场景 | 操作序列 | 结果 |
| --- | --- | --- |
| 滚动更新 | 排水 store-2 → partition=2 更新 → 排水 store-1 → partition=1 更新 → 排水 store-0 → partition=0 更新 | 3/3 实例更新，每轮仅 1 个实例受影响，60/60 数据完好 |
| 指定缩容 | 排水 store-2 → replicas=2 + excluded-ordinals="2"（同次提交） | 仅 store-2 被删除，其余实例 UID 不变，60/60 数据完好 |

核心结论：

1. **排水是安全停 Store 的前置条件**：Drain Job `SUCCEEDED` 后源 Segment `DRAINED`、used=0，此时停止/删除 Store 不丢数据；测试中每轮排水（76–124MiB，TCP）耗时 5–12 秒。
2. **RBG partition 滚动更新与排水流程可以组合成可控的逐实例升级**：`partition=2→1→0` 逐轮推进，每个新实例更新前先排水，旧实例 Pod 在 partition 保护下完全不动（UID 不变）。
3. **指定缩容（excluded-ordinals）与排水组合可精确移除指定实例**：replicas 与 excluded-ordinals 必须同次提交，且注解 key 在 JSON Patch 中需要 `~1` 转义。
4. **数据完整性验证**：所有阶段均通过客户端对 60 个 4MB 对象做 SHA256 全量校验，全程 0 失败。

经验与注意事项：

- `lmsysorg/sglang` 镜像内置的 Mooncake 版本可能不含排水 API，需确认 Master 版本支持 `/api/v1/drain_jobs`（本测试改用 `kvcacheai/mooncake:0.3.14`）。
- Master 的排水/管理 HTTP API 在 metrics/admin 端口（9003），不是 metadata 端口（8080）。
- Segment 名格式为 `PodIP:TransferEnginePort`，可用 Pod IP 前缀定位实例的 Segment；Store 重启后 TE 端口会变化，Segment 名随之变化。
- 客户端需要配置 `local_buffer_size > 0`，否则 put 报 -600（无法分配缓冲）。
- 只有 `SUCCEEDED` 才能停止源 Store；`active_units=0` 不是完成依据（见排水手册）。

## 9. 复现材料

测试脚本与产物：

- `assets/mooncake-service.yaml`：RBG 部署清单（kvcacheai/mooncake:0.3.14）
- `assets/mooncake_client_test.py`：客户端 put/verify 脚本（60 key × 4MB，SHA256 manifest）
- `assets/drain.py`：排水编排脚本（列出/创建/轮询/确认）
- `assets/mooncake-poc-manifest.json`：上传数据的 SHA256 清单
- `assets/rbg-before-scale-down.json` / `rbg-final.yaml`：缩容前后 RBG 快照
- `assets/repro-logs/`：第二轮复现验证的逐步原始输出

集群当前保留 `mooncake-poc` 命名空间（RBG `mooncake-service`，2 Store + 1 Master + 客户端 Pod `mooncake-client`），便于复核。清理命令：

```bash
kubectl delete rbg mooncake-service -n mooncake-poc
kubectl delete pod mooncake-client -n mooncake-poc
kubectl delete namespace mooncake-poc
```
