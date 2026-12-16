# Mooncake 排水流程复现指南

本文是在 `~/.kube/release.config` 集群上验证过的干净复现流程，只包含可正确执行的步骤、每步命令与真实输出，供其他人复现与验证。

> 复现验证说明：本指南第 2–7 节已由第二轮独立执行完整复核（2026-12-16），每一步的真实输出记录在附录 B。

测试目标：

1. 使用 RBG 部署 Mooncake（1 Master + 3 Store），上传数据；
2. 滚动更新：通过 `rolloutStrategy.rollingUpdate.partition` 控制进度，每次排水一个 Store、更新一个 Store；
3. 指定缩容：先排水一个 Store，再用 `excluded-ordinals` 精确删除该实例；
4. 每一步用客户端全量校验数据。

## 1. 前置条件

- Kubernetes 集群（本测试为 4 节点、每节点 4C/14.7Gi、无 GPU）；
- 已安装 RBG 控制器（`rbgs-system` 命名空间，本测试版本 `v0.9.0-1783856b`，CRD `rolebasedgroups.workloads.x-k8s.io` v1alpha2）；
- 本机 `kubectl`，并有集群写权限；
- 集群节点可拉取 Docker Hub 镜像。

镜像版本（重要）：

| 组件 | 镜像 | 说明 |
| --- | --- | --- |
| Master / Store / 客户端 | `kvcacheai/mooncake:0.3.14` | 必须使用支持 `/api/v1/drain_jobs` 的版本；`kvcacheai/mooncake` 官方镜像已含 Master、Store、Python 客户端 |

> 注意：不要使用 `lmsysorg/sglang` 镜像跑本 PoC。其内置 Mooncake 版本较老（0.3.9），Master 管理端口没有排水 API。

下文命令统一先设置：

```bash
export KUBECONFIG=~/.kube/release.config
export NS=mooncake-poc
```

## 2. 部署 Mooncake（RBG）

### 2.1 创建命名空间与 RBG

保存以下清单为 `mooncake-service.yaml`（随附在 `assets/mooncake-service.yaml`）：

```yaml
apiVersion: workloads.x-k8s.io/v1alpha2
kind: RoleBasedGroup
metadata:
  name: mooncake-service
  namespace: mooncake-poc
spec:
  roles:
    - name: mooncake-master
      replicas: 1
      servicePorts:
        - {name: rpc, port: 50051}
        - {name: metadata, port: 8080}
      annotations:
        rbg.workloads.x-k8s.io/role-instance-pattern: Stateful
      standalonePattern:
        template:
          spec:
            containers:
              - name: mooncake
                image: kvcacheai/mooncake:0.3.14
                command: [mooncake_master]
                args:
                  - --rpc_address
                  - $(POD_IP)
                  - --rpc_port
                  - "50051"
                  - --http_metadata_server_host
                  - $(POD_IP)
                  - --http_metadata_server_port
                  - "8080"
                  - --enable_http_metadata_server
                  - --metrics_port
                  - "9003"
                env:
                  - name: POD_IP
                    valueFrom:
                      fieldRef: {fieldPath: status.podIP}
                ports:
                  - {name: rpc, containerPort: 50051}
                  - {name: metadata, containerPort: 8080}
                readinessProbe:
                  tcpSocket: {port: 8080}
                  periodSeconds: 10
                resources:
                  requests: {cpu: "1", memory: "1Gi"}
                  limits: {memory: "2Gi"}
    - name: mooncake-store
      replicas: 3
      dependencies: [mooncake-master]
      annotations:
        rbg.workloads.x-k8s.io/role-instance-pattern: Stateful
      standalonePattern:
        template:
          spec:
            containers:
              - name: mooncake
                image: kvcacheai/mooncake:0.3.14
                command: [python3, -m, mooncake.mooncake_store_service]
                args: [--port, "8088"]
                env:
                  - name: POD_IP
                    valueFrom:
                      fieldRef: {fieldPath: status.podIP}
                  - {name: MOONCAKE_MASTER, value: "s-mooncake-service-mooncake-master:50051"}
                  - {name: MOONCAKE_TE_META_DATA_SERVER, value: "http://s-mooncake-service-mooncake-master:8080/metadata"}
                  - {name: MOONCAKE_GLOBAL_SEGMENT_SIZE, value: "2gb"}
                  - {name: MOONCAKE_LOCAL_BUFFER_SIZE, value: "0"}
                  - {name: MOONCAKE_PROTOCOL, value: tcp}
                  - {name: MOONCAKE_LOCAL_HOSTNAME, value: "$(POD_IP)"}
                ports:
                  - {name: http, containerPort: 8088}
                readinessProbe:
                  tcpSocket: {port: 8088}
                  periodSeconds: 10
                resources:
                  requests: {cpu: "1", memory: "4Gi"}
                  limits: {memory: "4Gi"}
```

说明：

- 本集群为 CPU-only，相对最佳实践缩小了资源：Store segment 2GB（原 30GB）、Store 1C/4Gi、Master 1C/1–2Gi；资源充足的集群可按最佳实践放大；
- 排水与管理 API 在 Master 的 `--metrics_port`（9003）上，务必保留该参数；
- 两个角色都是 `role-instance-pattern: Stateful`，这是 partition 滚动更新和 excluded-ordinals 指定缩容的前提。

部署：

```bash
kubectl create namespace mooncake-poc
kubectl apply -f mooncake-service.yaml
```

真实输出（附录 B 第 1 步）：

```text
namespace/mooncake-poc created
rolebasedgroup.workloads.x-k8s.io/mooncake-service created
```

### 2.2 验证部署就绪

```bash
kubectl wait --for=jsonpath='{.status.conditions[?(@.type=="Ready")].status}'=True \
  rbg/mooncake-service -n mooncake-poc --timeout=10m
kubectl get rbg mooncake-service -n mooncake-poc -o wide
kubectl get pods -n mooncake-poc -o wide
```

预期结果：

```text
NAME               READY   PROGRESSING   AGE
mooncake-service   True    Converged     ...

NAME                                     READY   STATUS    ...
pod/mooncake-service-mooncake-master-0   1/1     Running
pod/mooncake-service-mooncake-store-0    1/1     Running
pod/mooncake-service-mooncake-store-1    1/1     Running
pod/mooncake-service-mooncake-store-2    1/1     Running
```

镜像约 110MB，拉取很快（本测试约 8 秒/节点），全部 Ready 约 3 分钟。

真实输出（附录 B 第 2 步，本复核 24 秒即全部就绪）：

```text
rolebasedgroup.workloads.x-k8s.io/mooncake-service condition met
NAME               READY   PROGRESSING   AGE
mooncake-service   True    Converged     24s
NAME                                 READY   STATUS    RESTARTS   AGE   IP               NODE
pod/mooncake-service-mooncake-master-0   1/1     Running   0   24s   10.0.0.4     node-2
pod/mooncake-service-mooncake-store-0    1/1     Running   0   13s   10.0.0.2   node-3
pod/mooncake-service-mooncake-store-1    1/1     Running   0   13s   10.0.0.5     node-4
pod/mooncake-service-mooncake-store-2    1/1     Running   0   13s   10.0.0.6     node-2
```

检查 Master 已注册 3 个 Store：

```bash
kubectl logs mooncake-service-mooncake-master-0 -n mooncake-poc -c mooncake --tail=5 | grep "Master Admin Metrics"
```

预期看到 `Clients: 3`、`Mem Storage: 0 B / 6.00 GB`（3 × 2GB）。

真实输出（附录 B 第 3 步，已截取关键片段）：

```text
I1216 09:01:32.826195 27 master_admin_service.cpp:315] Master Admin Metrics: role=leader,
state=serving, service_ready=true, master={Mem Storage: 0 B / 6.00 GB (0.0%) | ... | Keys: 0 ...}
```

### 2.3 确认排水 API 可用

镜像内没有 curl，用 Python：

```bash
kubectl exec mooncake-service-mooncake-store-0 -n mooncake-poc -c mooncake -- \
  python3 -c "import urllib.request; print(urllib.request.urlopen('http://s-mooncake-service-mooncake-master:9003/get_segments_detail', timeout=5).read().decode())"
```

预期返回（IP/端口以实际为准）：

```json
{"total_segments":3,"segments":[
  {"segment_name":"<store0-ip>:<port>","status":"OK","allocator_used_bytes":0,"allocator_capacity_bytes":2147483648,...},
  {"segment_name":"<store1-ip>:<port>","status":"OK",...},
  {"segment_name":"<store2-ip>:<port>","status":"OK",...}]}
```

关键事实：**Segment 名 = `PodIP:TransferEnginePort`**，后续可用 Pod IP 前缀定位某个 Store 的 Segment。

真实输出（附录 B 第 4 步，已格式化，仅保留关键字段）：

```json
{"total_segments":3,"segments":[
  {"segment_name":"10.0.0.6:13726","status":"OK","allocator_used_bytes":0,"allocator_capacity_bytes":2147483648},
  {"segment_name":"10.0.0.2:13458","status":"OK","allocator_used_bytes":0,"allocator_capacity_bytes":2147483648},
  {"segment_name":"10.0.0.5:13204","status":"OK","allocator_used_bytes":0,"allocator_capacity_bytes":2147483648}]}
```

## 3. 上传测试数据

### 3.1 创建客户端 Pod 并上传脚本

```bash
kubectl run mooncake-client -n mooncake-poc --restart=Never \
  --image=kvcacheai/mooncake:0.3.14 --command -- sleep 3600
kubectl wait --for=condition=Ready pod/mooncake-client -n mooncake-poc --timeout=5m
kubectl cp mooncake_client_test.py mooncake-poc/mooncake-client:/tmp/mooncake_client_test.py
```

真实输出（附录 B 第 5 步）：

```text
pod/mooncake-client created
pod/mooncake-client condition met
```

`mooncake_client_test.py`（随附在 `assets/mooncake_client_test.py`）核心逻辑：

```python
from mooncake.store import MooncakeDistributedStore
import socket

store = MooncakeDistributedStore()
# 纯客户端：global_segment_size=0（不对外提供存储），local_buffer_size=64MB（put/get 缓冲）
store.setup(
    socket.gethostbyname(socket.gethostname()),
    "http://s-mooncake-service-mooncake-master:8080/metadata",
    0, 64 * 1024 * 1024, "tcp", "",
    "s-mooncake-service-mooncake-master:50051",
)
store.put(key, payload)   # 返回 0 表示成功
store.get(key)            # 返回 bytes
```

要点：

- `local_buffer_size` 必须 > 0，否则 put 返回 -600（分配缓冲失败）；
校验用 key+SHA256 manifest，`verify` 子命令逐 key get 并比对。

### 3.2 上传并校验

```bash
# 上传 60 个 key（poc/key-0000 ~ poc/key-0059），每个 4MB，共 240MB
kubectl exec mooncake-client -n mooncake-poc -- \
  python3 /tmp/mooncake_client_test.py put 60 4096

# 全量校验
kubectl exec mooncake-client -n mooncake-poc -- \
  python3 /tmp/mooncake_client_test.py verify 60 4096
```

预期结果：

```text
PUT_DONE count=60 size_kb=4096
VERIFY_DONE total=60 ok=60
```

查看数据分布：

```bash
kubectl exec mooncake-client -n mooncake-poc -- python3 -c "
import urllib.request, json
for s in json.load(urllib.request.urlopen('http://s-mooncake-service-mooncake-master:9003/get_segments_detail', timeout=5))['segments']:
    print(s['segment_name'], 'status=', s['status'], 'used=', s['allocator_used_bytes'], 'capacity=', s['allocator_capacity_bytes'])
"
```

预期：3 个 Segment 都是 `OK`，used 合计约 240MiB，数据均衡分布在 3 个 Store 上（本测试约 68/76/96MiB）。

真实输出（附录 B 第 6–8 步）：

```text
PUT_DONE count=60 size_kb=4096
VERIFY_DONE total=60 ok=60
10.0.0.6:13726 status= OK used= 88080384 capacity= 2147483648
10.0.0.2:13458 status= OK used= 104857600 capacity= 2147483648
10.0.0.5:13204 status= OK used= 58720256 capacity= 2147483648
```

## 4. 滚动更新：排水 + partition 逐实例更新

更新策略：`partition=2 → 1 → 0`，每轮先排水再放行更新。更新内容为镜像 `kvcacheai/mooncake:0.3.14` → `kvcacheai/mooncake:latest`（同内容不同 tag，用于验证机制；生产中替换为真实新镜像即可）。

每轮流程固定为四步：**记录 Pod UID → 排水 → patch（partition + 镜像）→ 等待更新并验证**。

### 4.1 通用排水脚本

`drain.py`（随附在 `assets/drain.py`）用法：

```bash
kubectl exec mooncake-client -n mooncake-poc -- \
  python3 /tmp/drain.py <source_pod_ip> [target_pod_ip ...]
```

它按 Pod IP 前缀找到源/目标 Segment，创建 drain job 并轮询到终态。核心调用：

```text
POST http://s-mooncake-service-mooncake-master:9003/api/v1/drain_jobs
{"segments": ["<source-segment>"],
 "target_segments": ["<target-segment-1>", "<target-segment-2>"],
 "max_concurrency": 4}

GET  /api/v1/drain_jobs/query?job_id=<job_id>   # 轮询，直到 status_name=SUCCEEDED
GET  /api/v1/segments/status?segment=<name>     # 确认源 Segment 变为 DRAINED
```

上传脚本：

```bash
kubectl cp drain.py mooncake-poc/mooncake-client:/tmp/drain.py
kubectl get pods -n mooncake-poc -l rbg.workloads.x-k8s.io/role-name=mooncake-store \
  -o custom-columns='NAME:.metadata.name,UID:.metadata.uid,IP:.status.podIP'
```

记下三个 Store 的 Pod IP 与 UID。下文以本测试的值举例（复现时替换为你的实际值）：

| Pod | UID（前 8 位） | Pod IP |
| --- | --- | --- |
| store-0 | ea26b4bf | 10.0.0.7 |
| store-1 | 6811ed1d | 10.0.0.8 |
| store-2 | b4dbe0a0 | 10.0.0.9 |

真实输出（附录 B 第 9 步）：

```text
NAME                                UID                                    IP
mooncake-service-mooncake-store-0   99cc918a-a3bc-4ea3-b8c8-f81de4298369   10.0.0.2
mooncake-service-mooncake-store-1   42d2eb57-a0bc-4d15-8060-35ade4c0ff33   10.0.0.5
mooncake-service-mooncake-store-2   df54af12-09a7-4f1e-8dbc-9a74d4114487   10.0.0.6
```

### 4.2 第 1 轮：store-2（partition=2）

1）排水 store-2 到 store-0/store-1：

```bash
kubectl exec mooncake-client -n mooncake-poc -- \
  python3 /tmp/drain.py 10.0.0.9 10.0.0.7 10.0.0.8
```

预期输出（耗时约 5 秒，数据量约 76MiB）：

```text
source segments: ['10.0.0.9:13697']
target segments: ['10.0.0.7:13158', '10.0.0.8:12312']
== status before ==
{'success': True, 'segment': '10.0.0.9:13697', 'status_name': 'OK', ...}
== create drain job ==
{"success": true, "job_id": "...", "status": "CREATED", ...}
[poll 1] {... "status_name": "SUCCEEDED", "succeeded_units": 19, "active_units": 0, "migrated_bytes": 79691776, "message": "Drain job finished successfully"}
== status after ==
{'success': True, 'segment': '10.0.0.9:13697', 'status': 3, 'status_name': 'DRAINED', ...}
== final segments ==
10.0.0.9:13697 status= DRAINED used= 0 capacity= 0
```

必须确认：`status_name=SUCCEEDED` 且源 Segment 为 `DRAINED`、`used=0`（只有 SUCCEEDED 才允许停止源 Store）。

真实输出（附录 B 第 10 步）：

```text
source segments: ['10.0.0.6:13726']
target segments: ['10.0.0.2:13458', '10.0.0.5:13204']
[poll 2] {... "status_name": "SUCCEEDED", "succeeded_units": 21, "active_units": 0, "migrated_bytes": 88080384, "message": "Drain job finished successfully"}
== status after ==
{'success': True, 'segment': '10.0.0.6:13726', 'status': 3, 'status_name': 'DRAINED', ...}
== final segments ==
10.0.0.6:13726 status=DRAINED used=0 capacity=0
10.0.0.2:13458 status=OK used=125829120 capacity=2147483648
10.0.0.5:13204 status=OK used=125829120 capacity=2147483648
```

2）数据校验：

```bash
kubectl exec mooncake-client -n mooncake-poc -- \
  python3 /tmp/mooncake_client_test.py verify 60 4096
# 预期：VERIFY_DONE total=60 ok=60
```

3）提交更新（`partition=2` 与新镜像一次 patch）：

```bash
kubectl patch rbg mooncake-service -n mooncake-poc --type=json -p='[
  {"op":"test","path":"/spec/roles/1/name","value":"mooncake-store"},
  {"op":"add","path":"/spec/roles/1/rolloutStrategy","value":{"type":"RollingUpdate","rollingUpdate":{"type":"RecreatePod","partition":2,"maxUnavailable":1,"maxSurge":0}}},
  {"op":"replace","path":"/spec/roles/1/standalonePattern/template/spec/containers/0/image","value":"kvcacheai/mooncake:latest"}
]'
```

4）等待 store-2 重建并验证：

```bash
kubectl wait --for=condition=Ready pod/mooncake-service-mooncake-store-2 -n mooncake-poc --timeout=10m
kubectl get pods -n mooncake-poc -l rbg.workloads.x-k8s.io/role-name=mooncake-store \
  -o custom-columns='NAME:.metadata.name,UID:.metadata.uid,IP:.status.podIP,IMAGE:.spec.containers[*].image'
```

预期：

- store-2 的 UID 改变、镜像变为 `kvcacheai/mooncake:latest`；
- store-0/store-1 的 UID、镜像、启动时间完全不变（partition 保护生效）；
再次查 segments：store-2 旧 DRAINED Segment 消失，新 Segment（同 Pod IP、新 TE 端口）注册为 `OK`、used=0；数据校验 60/60。

真实输出（附录 B 第 11 步）：

```text
rolebasedgroup.workloads.x-k8s.io/mooncake-service patched
pod/mooncake-service-mooncake-store-2 condition met
NAME                                UID                                    IP               IMAGE
mooncake-service-mooncake-store-0   99cc918a-a3bc-4ea3-b8c8-f81de4298369   10.0.0.2   kvcacheai/mooncake:0.3.14
mooncake-service-mooncake-store-1   42d2eb57-a0bc-4d15-8060-35ade4c0ff33   10.0.0.5     kvcacheai/mooncake:0.3.14
mooncake-service-mooncake-store-2   539da64c-4189-4fdb-ac61-af14219f604a   10.0.0.6     kvcacheai/mooncake:latest
10.0.0.6:13730 status= OK used= 0
10.0.0.2:13458 status= OK used= 125829120
10.0.0.5:13204 status= OK used= 125829120
VERIFY_DONE total=60 ok=60
```

> 重要（等待重建的时机）：`kubectl wait --for=condition=Ready` 在旧 Pod 仍是 Ready 状态时可能立即返回（Pod 条件尚未翻转为删除中）。因此判断“store-2 已重建”应以 **Pod UID 改变 + 镜像更新** 为准；必要时在 wait 前后重复执行 `kubectl get pods ...`。本复核中 wait 命令第一次返回时旧 Pod 尚在列表中，数秒后再次查询才看到新 UID（见附录 B 第 11 步）。第 2、3 轮给出的 UID 轮询循环可避免该问题，建议第 1 轮也采用同样方式。

### 4.3 第 2 轮：store-1（partition=1）

1）排水 store-1 到 store-0 与**已更新的** store-2（用 store-2 的新 IP）：

```bash
kubectl exec mooncake-client -n mooncake-poc -- \
  python3 /tmp/drain.py 10.0.0.8 10.0.0.7 10.0.0.9
```

预期：约 9 秒 SUCCEEDED，`migrated_bytes` ≈ store-1 的 used（本测试 121634816），源 Segment `DRAINED`、used=0；verify 60/60。

真实输出（附录 B 第 12 步）：

```text
[poll 2] {... "status_name": "SUCCEEDED", "succeeded_units": 30, "migrated_bytes": 125829120, "message": "Drain job finished successfully"}
== status after ==
{'segment': '10.0.0.5:13204', 'status_name': 'DRAINED', ...}
10.0.0.5:13204 status=DRAINED used=0 capacity=0
VERIFY_DONE total=60 ok=60
```

2）把 partition 从 2 降为 1：

```bash
kubectl patch rbg mooncake-service -n mooncake-poc --type=json -p='[
  {"op":"test","path":"/spec/roles/1/name","value":"mooncake-store"},
  {"op":"replace","path":"/spec/roles/1/rolloutStrategy/rollingUpdate/partition","value":1}
]'
```

3）等待 store-1 重建：

```bash
OLD_UID=$(kubectl get pod mooncake-service-mooncake-store-1 -n mooncake-poc -o jsonpath='{.metadata.uid}')
for i in $(seq 1 60); do
  sleep 2
  [ "$(kubectl get pod mooncake-service-mooncake-store-1 -n mooncake-poc -o jsonpath='{.metadata.uid}')" != "$OLD_UID" ] && break
done
kubectl wait --for=condition=Ready pod/mooncake-service-mooncake-store-1 -n mooncake-poc --timeout=10m
```

预期：store-1 UID 改变并运行 `latest`；store-0 仍为原 UID/`0.3.14`；store-1 新 Segment 注册为 `OK`；verify 60/60。

真实输出（附录 B 第 13 步）：

```text
pod/mooncake-service-mooncake-store-1 condition met
NAME                                UID                                    IP               IMAGE
mooncake-service-mooncake-store-0   99cc918a-a3bc-4ea3-b8c8-f81de4298369   10.0.0.2   kvcacheai/mooncake:0.3.14
mooncake-service-mooncake-store-1   f9734083-01e5-4056-b2c4-b6ae7a7e8504   10.0.0.5     kvcacheai/mooncake:latest
mooncake-service-mooncake-store-2   539da64c-4189-4fdb-ac61-af14219f604a   10.0.0.6     kvcacheai/mooncake:latest
10.0.0.5:14185 status= OK used= 0
10.0.0.6:13730 status= OK used= 125829120
10.0.0.2:13458 status= OK used= 125829120
VERIFY_DONE total=60 ok=60
```

### 4.4 第 3 轮：store-0（partition=0）

1）排水 store-0 到已更新的 store-1/store-2：

```bash
kubectl exec mooncake-client -n mooncake-poc -- \
  python3 /tmp/drain.py 10.0.0.7 10.0.0.8 10.0.0.9
```

预期：约 12 秒 SUCCEEDED（首轮 poll 可能先出现 `blocked_units`，随后正常推进），源 Segment `DRAINED`、used=0；verify 60/60。

真实输出（附录 B 第 14 步）：

```text
[poll 2] {... "status_name": "SUCCEEDED", "succeeded_units": 30, "migrated_bytes": 125829120, ...}
10.0.0.2:13458 status=DRAINED used=0 capacity=0
VERIFY_DONE total=60 ok=60
```

2）partition 降为 0：

```bash
kubectl patch rbg mooncake-service -n mooncake-poc --type=json -p='[
  {"op":"test","path":"/spec/roles/1/name","value":"mooncake-store"},
  {"op":"replace","path":"/spec/roles/1/rolloutStrategy/rollingUpdate/partition","value":0}
]'
```

3）等待 store-0 重建并做最终验证：

```bash
OLD_UID=$(kubectl get pod mooncake-service-mooncake-store-0 -n mooncake-poc -o jsonpath='{.metadata.uid}')
for i in $(seq 1 60); do
  sleep 2
  [ "$(kubectl get pod mooncake-service-mooncake-store-0 -n mooncake-poc -o jsonpath='{.metadata.uid}')" != "$OLD_UID" ] && break
done
kubectl wait --for=condition=Ready pod/mooncake-service-mooncake-store-0 -n mooncake-poc --timeout=10m
kubectl get rbg mooncake-service -n mooncake-poc -o wide
kubectl exec mooncake-client -n mooncake-poc -- \
  python3 /tmp/mooncake_client_test.py verify 60 4096
```

预期：

```text
NAME               READY   PROGRESSING   AGE
mooncake-service   True    Converged     ...

VERIFY_DONE total=60 ok=60
```

三个 Store 全部运行新镜像，各持有新注册 Segment；数据集中在最后排水时接收的 2 个 Segment（本测试 124/116MiB），第三个新 Segment used=0。

真实输出（附录 B 第 15 步）：

```text
pod/mooncake-service-mooncake-store-0 condition met
NAME               READY   PROGRESSING   AGE
mooncake-service   True    Converged     9m8s
NAME                                UID                                    IP               IMAGE
mooncake-service-mooncake-store-0   699a8f8f-4695-4ee2-a1b4-fea3a3372e59   10.0.0.2   kvcacheai/mooncake:latest
mooncake-service-mooncake-store-1   f9734083-01e5-4056-b2c4-b6ae7a7e8504   10.0.0.5     kvcacheai/mooncake:latest
mooncake-service-mooncake-store-2   539da64c-4189-4fdb-ac61-af14219f604a   10.0.0.6     kvcacheai/mooncake:latest
VERIFY_DONE total=60 ok=60
10.0.0.2:13922 status= OK used= 0
10.0.0.5:14185 status= OK used= 125829120
10.0.0.6:13730 status= OK used= 125829120
```

## 5. 指定缩容：排水 + excluded-ordinals

### 5.1 排水待删除实例（以 store-2 为例）

```bash
kubectl exec mooncake-client -n mooncake-poc -- \
  python3 /tmp/drain.py 10.0.0.9 10.0.0.7 10.0.0.8
```

预期：约 9 秒 SUCCEEDED、`migrated_bytes` ≈ store-2 的 used；store-2 Segment `DRAINED`、used=0；verify 60/60。

真实输出（附录 B 第 16 步）：

```text
[poll 2] {... "status_name": "SUCCEEDED", "succeeded_units": 30, "migrated_bytes": 125829120, ...}
10.0.0.6:13730 status=DRAINED used=0 capacity=0
VERIFY_DONE total=60 ok=60
```

### 5.2 一次性提交 replicas 与 excluded-ordinals

`replicas` 与 `excluded-ordinals` **必须在同一次编辑中提交**，否则普通缩容不保证删除的是排水过的实例。注解 key 含 `/`，JSON Patch 路径需转义为 `~1`：

```bash
kubectl patch rbg mooncake-service -n mooncake-poc --type=json -p='[
  {"op":"test","path":"/spec/roles/1/name","value":"mooncake-store"},
  {"op":"add","path":"/spec/roles/1/annotations/rbg.workloads.x-k8s.io~1excluded-ordinals","value":"2"},
  {"op":"replace","path":"/spec/roles/1/replicas","value":2}
]'
```

### 5.3 验证缩容结果

```bash
# 等待 store-2 Pod 消失（本测试约 4 秒）
for i in $(seq 1 60); do
  sleep 2
  kubectl get pod mooncake-service-mooncake-store-2 -n mooncake-poc >/dev/null 2>&1 || { echo removed; break; }
done

kubectl get roleinstanceset mooncake-service-mooncake-store -n mooncake-poc \
  -o jsonpath='{.spec.replicas}{"\n"}{.metadata.annotations}{"\n"}'
kubectl get pods -n mooncake-poc -l rbg.workloads.x-k8s.io/role-name=mooncake-store \
  -o custom-columns='NAME:.metadata.name,UID:.metadata.uid,IP:.status.podIP'
kubectl get rbg mooncake-service -n mooncake-poc -o wide
```

预期：

```text
2
{"rbg.workloads.x-k8s.io/excluded-ordinals":"2","rbg.workloads.x-k8s.io/role-instance-pattern":"Stateful","rbg.workloads.x-k8s.io/role-size":"2"}

NAME                                UID        IP              IMAGE
mooncake-service-mooncake-store-0   <不变>      ...             kvcacheai/mooncake:latest
mooncake-service-mooncake-store-1   <不变>      ...             kvcacheai/mooncake:latest
mooncake-service-mooncake-store-2   （已删除）

NAME               READY   PROGRESSING   AGE
mooncake-service   True    Converged     ...
```

关键验证点：只删除 ordinal 2；store-0/store-1 的 Pod UID 与缩容前一致（未被重建）。

真实输出（附录 B 第 17 步）：

```text
rolebasedgroup.workloads.x-k8s.io/mooncake-service patched
removed
2
{"rbg.workloads.x-k8s.io/excluded-ordinals":"2","rbg.workloads.x-k8s.io/role-instance-pattern":"Stateful","rbg.workloads.x-k8s.io/role-size":"2"}
NAME                                UID                                    IP
mooncake-service-mooncake-store-0   699a8f8f-4695-4ee2-a1b4-fea3a3372e59   10.0.0.2
mooncake-service-mooncake-store-1   f9734083-01e5-4056-b2c4-b6ae7a7e8504   10.0.0.5
NAME               READY   PROGRESSING   AGE
mooncake-service   True    Converged     9m42s
```

### 5.4 缩容后数据校验

```bash
kubectl exec mooncake-client -n mooncake-poc -- python3 -c "
import urllib.request, json
for s in json.load(urllib.request.urlopen('http://s-mooncake-service-mooncake-master:9003/get_segments_detail', timeout=5))['segments']:
    print(s['segment_name'], 'status=', s['status'], 'used=', s['allocator_used_bytes'])
"
kubectl exec mooncake-client -n mooncake-poc -- \
  python3 /tmp/mooncake_client_test.py verify 60 4096
```

预期：仅剩 2 个 Segment（store-2 的 DRAINED Segment 随进程退出自动注销），二者合计约 240MiB；`VERIFY_DONE total=60 ok=60`。

真实输出（附录 B 第 18 步）：

```text
10.0.0.2:13922 status= OK used= 125829120
10.0.0.5:14185 status= OK used= 125829120
VERIFY_DONE total=60 ok=60
```

## 6. 结果判据（复现验收标准）

| 阶段 | 必须满足 |
| --- | --- |
| 部署 | RBG Ready=True/Converged；4 Pod 全 Running；Master 日志 Clients: 3、总容量 6GB |
| 上传 | PUT_DONE 60；3 个 Segment 均有数据；VERIFY 60/60 |
| 每轮排水 | drain job `status_name=SUCCEEDED`；源 Segment `DRAINED`、used=0；VERIFY 60/60 |
| 每轮更新 | 仅目标实例 UID/镜像变化；其余实例 UID 不变；新 Segment 注册 OK；VERIFY 60/60 |
| 指定缩容 | 仅 excluded-ordinals 指定实例删除；其余实例 UID 不变；VERIFY 60/60 |

## 7. 清理

```bash
kubectl delete rbg mooncake-service -n mooncake-poc
kubectl delete pod mooncake-client -n mooncake-poc
kubectl delete namespace mooncake-poc
```

## 8. 附：随附材料

| 文件 | 用途 |
| --- | --- |
| `assets/mooncake-service.yaml` | RBG 部署清单 |
| `assets/mooncake_client_test.py` | 数据上传/校验脚本 |
| `assets/drain.py` | 排水编排脚本 |
| `assets/mooncake-poc-manifest.json` | 本轮测试数据的 SHA256 清单（仅供参考，复现时按自己的 manifest 校验） |

另：完整测试过程记录（含踩坑与原始输出）见 `mooncake-drain-poc.md`。

## 附录 A：严格复现注意事项

以下要点来自第二轮独立复现验证，按本指南执行时需要特别注意：

1. **从干净环境开始**。开始复现前先执行第 7 节清理命令；若命名空间已删除则第 2.1 节两条命令输出如正文所示，否则会得到 `AlreadyExists`/`configured` 而非 `created`。
2. **不要在流程中途重复 `kubectl apply`**。缩容阶段用 patch 修改的 `replicas=2`、`excluded-ordinals` 与 `rolloutStrategy` 不在 YAML 文件里；此时再执行 `kubectl apply -f mooncake-service.yaml` 会把 spec 改回 3 副本/0.3.14，触发回扩与反向滚动，且已排空删除的实例重启后不恢复数据，可能造成部分 key 读不到。本指南的命令序列不需要任何中途 apply。
3. **第 1 轮判断“已重建”的可靠方式**。`kubectl wait --for=condition=Ready pod/...store-2` 可能在旧 Pod 尚处于 Ready 时立即返回；判断依据应为 Pod UID 改变 + 镜像更新。第 2、3 轮正文中的 UID 轮询循环是可靠写法，第 1 轮建议同样使用。
4. **等待时间参考**（240MB 数据、TCP、max_concurrency=4）：每轮排水 6–12 秒；每轮更新重建 3–90 秒（取决于镜像是否已在本节点缓存）。复现中按 UID 轮询循环等待即可，无需固定 sleep。

## 附录 B：第二轮复现验证真实输出

以下为 2026-12-16 第二轮按本指南从零执行时采集的真实输出（完整原始日志见 `assets/repro-logs/`；Pod IP、端口、UID、job_id、字节数在不同环境会不同）。

### B.1 部署与就绪

```text
$ kubectl create namespace mooncake-poc
namespace/mooncake-poc created
$ kubectl apply -f mooncake-service.yaml
rolebasedgroup.workloads.x-k8s.io/mooncake-service created
$ kubectl wait --for=jsonpath='{.status.conditions[?(@.type=="Ready")].status}'=True rbg/mooncake-service -n mooncake-poc --timeout=10m
rolebasedgroup.workloads.x-k8s.io/mooncake-service condition met
$ kubectl get rbg mooncake-service -n mooncake-poc -o wide
NAME               READY   PROGRESSING   AGE
mooncake-service   True    Converged     24s
$ kubectl get pods -n mooncake-poc -o wide
NAME                                 READY   STATUS    RESTARTS   AGE   IP               NODE
mooncake-service-mooncake-master-0   1/1     Running   0          24s   10.0.0.4     node-2
mooncake-service-mooncake-store-0    1/1     Running   0          13s   10.0.0.2   node-3
mooncake-service-mooncake-store-1    1/1     Running   0          13s   10.0.0.5     node-4
mooncake-service-mooncake-store-2    1/1     Running   0          13s   10.0.0.6     node-2
$ kubectl logs mooncake-service-mooncake-master-0 -n mooncake-poc -c mooncake --tail=5 | grep "Master Admin Metrics"
I1216 09:01:32.826195 27 master_admin_service.cpp:315] Master Admin Metrics: role=leader, state=serving, service_ready=true,
master={Mem Storage: 0 B / 6.00 GB (0.0%) | ... | Keys: 0 (soft-pinned: 0) | Clients: 3 | ...}
```

### B.2 排水 API 验证

```text
{"total_segments":3,"segments":[
  {"segment_name":"10.0.0.6:13726","status":"OK","allocator_used_bytes":0,"allocator_capacity_bytes":2147483648},
  {"segment_name":"10.0.0.2:13458","status":"OK","allocator_used_bytes":0,"allocator_capacity_bytes":2147483648},
  {"segment_name":"10.0.0.5:13204","status":"OK","allocator_used_bytes":0,"allocator_capacity_bytes":2147483648}]}
```

### B.3 客户端与数据上传

```text
$ kubectl run mooncake-client ...
pod/mooncake-client created
$ kubectl wait --for=condition=Ready pod/mooncake-client -n mooncake-poc --timeout=5m
pod/mooncake-client condition met
$ kubectl exec mooncake-client -n mooncake-poc -- python3 /tmp/mooncake_client_test.py put 60 4096
PUT_DONE count=60 size_kb=4096
$ kubectl exec mooncake-client -n mooncake-poc -- python3 /tmp/mooncake_client_test.py verify 60 4096
VERIFY_DONE total=60 ok=60
10.0.0.6:13726 status= OK used= 88080384 capacity= 2147483648
10.0.0.2:13458 status= OK used= 104857600 capacity= 2147483648
10.0.0.5:13204 status= OK used= 58720256 capacity= 2147483648
$ kubectl get pods -n mooncake-poc -l rbg.workloads.x-k8s.io/role-name=mooncake-store -o custom-columns='NAME:.metadata.name,UID:.metadata.uid,IP:.status.podIP'
NAME                                UID                                    IP
mooncake-service-mooncake-store-0   99cc918a-a3bc-4ea3-b8c8-f81de4298369   10.0.0.2
mooncake-service-mooncake-store-1   42d2eb57-a0bc-4d15-8060-35ade4c0ff33   10.0.0.5
mooncake-service-mooncake-store-2   df54af12-09a7-4f1e-8dbc-9a74d4114487   10.0.0.6
```

### B.4 第 1 轮：store-2 排水 + 更新

```text
$ kubectl exec mooncake-client -n mooncake-poc -- python3 /tmp/drain.py 10.0.0.6 10.0.0.2 10.0.0.5
source segments: ['10.0.0.6:13726']
target segments: ['10.0.0.2:13458', '10.0.0.5:13204']
== status before ==
{'segment': '10.0.0.6:13726', 'status_name': 'OK', ...}
== create drain job ==
{"success": true, "job_id": "11262390747277798083-11031201891897324946", "status": "CREATED", ...}
[poll 2] {"status_name": "SUCCEEDED", "succeeded_units": 21, "failed_units": 0, "active_units": 0,
           "migrated_bytes": 88080384, "message": "Drain job finished successfully"}
== status after ==
{'segment': '10.0.0.6:13726', 'status': 3, 'status_name': 'DRAINED', ...}
== final segments ==
10.0.0.6:13726 status=DRAINED used=0 capacity=0
10.0.0.2:13458 status=OK used=125829120 capacity=2147483648
10.0.0.5:13204 status=OK used=125829120 capacity=2147483648
VERIFY_DONE total=60 ok=60

$ kubectl patch rbg mooncake-service ... (partition=2 + image=latest)
rolebasedgroup.workloads.x-k8s.io/mooncake-service patched
$ kubectl wait --for=condition=Ready pod/mooncake-service-mooncake-store-2 ...
pod/mooncake-service-mooncake-store-2 condition met
$ kubectl get pods ...（UID 改变、镜像更新；store-0/1 不变）
NAME                                UID                                    IP               IMAGE
mooncake-service-mooncake-store-0   99cc918a-a3bc-4ea3-b8c8-f81de4298369   10.0.0.2   kvcacheai/mooncake:0.3.14
mooncake-service-mooncake-store-1   42d2eb57-a0bc-4d15-8060-35ade4c0ff33   10.0.0.5     kvcacheai/mooncake:0.3.14
mooncake-service-mooncake-store-2   539da64c-4189-4fdb-ac61-af14219f604a   10.0.0.6     kvcacheai/mooncake:latest
10.0.0.6:13730 status= OK used= 0
10.0.0.2:13458 status= OK used= 125829120
10.0.0.5:13204 status= OK used= 125829120
VERIFY_DONE total=60 ok=60
```

### B.5 第 2 轮：store-1 排水 + 更新

```text
$ kubectl exec mooncake-client -n mooncake-poc -- python3 /tmp/drain.py 10.0.0.5 10.0.0.2 10.0.0.6
source segments: ['10.0.0.5:13204']
target segments: ['10.0.0.6:13730', '10.0.0.2:13458']
[poll 2] {"status_name": "SUCCEEDED", "succeeded_units": 30, "migrated_bytes": 125829120, ...}
== status after ==
{'segment': '10.0.0.5:13204', 'status_name': 'DRAINED', ...}
10.0.0.5:13204 status=DRAINED used=0 capacity=0
VERIFY_DONE total=60 ok=60

$ kubectl patch ... partition 2→1
rolebasedgroup.workloads.x-k8s.io/mooncake-service patched
$ kubectl wait --for=condition=Ready pod/mooncake-service-mooncake-store-1 ...
pod/mooncake-service-mooncake-store-1 condition met
NAME                                UID                                    IP               IMAGE
mooncake-service-mooncake-store-0   99cc918a-a3bc-4ea3-b8c8-f81de4298369   10.0.0.2   kvcacheai/mooncake:0.3.14
mooncake-service-mooncake-store-1   f9734083-01e5-4056-b2c4-b6ae7a7e8504   10.0.0.5     kvcacheai/mooncake:latest
mooncake-service-mooncake-store-2   539da64c-4189-4fdb-ac61-af14219f604a   10.0.0.6     kvcacheai/mooncake:latest
10.0.0.5:14185 status= OK used= 0
10.0.0.6:13730 status= OK used= 125829120
10.0.0.2:13458 status= OK used= 125829120
VERIFY_DONE total=60 ok=60
```

### B.6 第 3 轮：store-0 排水 + 更新

```text
$ kubectl exec mooncake-client -n mooncake-poc -- python3 /tmp/drain.py 10.0.0.2 10.0.0.5 10.0.0.6
source segments: ['10.0.0.2:13458']
target segments: ['10.0.0.5:14185', '10.0.0.6:13730']
[poll 2] {"status_name": "SUCCEEDED", "succeeded_units": 30, "migrated_bytes": 125829120, ...}
10.0.0.2:13458 status=DRAINED used=0 capacity=0
VERIFY_DONE total=60 ok=60

$ kubectl patch ... partition 1→0
rolebasedgroup.workloads.x-k8s.io/mooncake-service patched
$ kubectl wait --for=condition=Ready pod/mooncake-service-mooncake-store-0 ...
pod/mooncake-service-mooncake-store-0 condition met
NAME               READY   PROGRESSING   AGE
mooncake-service   True    Converged     9m8s
NAME                                UID                                    IP               IMAGE
mooncake-service-mooncake-store-0   699a8f8f-4695-4ee2-a1b4-fea3a3372e59   10.0.0.2   kvcacheai/mooncake:latest
mooncake-service-mooncake-store-1   f9734083-01e5-4056-b2c4-b6ae7a7e8504   10.0.0.5     kvcacheai/mooncake:latest
mooncake-service-mooncake-store-2   539da64c-4189-4fdb-ac61-af14219f604a   10.0.0.6     kvcacheai/mooncake:latest
VERIFY_DONE total=60 ok=60
10.0.0.2:13922 status= OK used= 0
10.0.0.5:14185 status= OK used= 125829120
10.0.0.6:13730 status= OK used= 125829120
```

### B.7 指定缩容

```text
$ kubectl exec mooncake-client -n mooncake-poc -- python3 /tmp/drain.py 10.0.0.6 10.0.0.2 10.0.0.5
source segments: ['10.0.0.6:13730']
target segments: ['10.0.0.2:13922', '10.0.0.5:14185']
[poll 2] {"status_name": "SUCCEEDED", "succeeded_units": 30, "migrated_bytes": 125829120, ...}
10.0.0.6:13730 status=DRAINED used=0 capacity=0
VERIFY_DONE total=60 ok=60

$ kubectl patch ... replicas=2 + excluded-ordinals=2
rolebasedgroup.workloads.x-k8s.io/mooncake-service patched
removed
$ kubectl get roleinstanceset mooncake-service-mooncake-store -n mooncake-poc -o jsonpath='{.spec.replicas}{"\n"}{.metadata.annotations}{"\n"}'
2
{"rbg.workloads.x-k8s.io/excluded-ordinals":"2","rbg.workloads.x-k8s.io/role-instance-pattern":"Stateful","rbg.workloads.x-k8s.io/role-size":"2"}
$ kubectl get pods ...
NAME                                UID                                    IP
mooncake-service-mooncake-store-0   699a8f8f-4695-4ee2-a1b4-fea3a3372e59   10.0.0.2
mooncake-service-mooncake-store-1   f9734083-01e5-4056-b2c4-b6ae7a7e8504   10.0.0.5
$ kubectl get rbg ...
NAME               READY   PROGRESSING   AGE
mooncake-service   True    Converged     9m42s
10.0.0.2:13922 status= OK used= 125829120
10.0.0.5:14185 status= OK used= 125829120
VERIFY_DONE total=60 ok=60
```
