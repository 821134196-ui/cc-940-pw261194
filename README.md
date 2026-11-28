# disksim — 节点本地磁盘回收模拟器

模拟 kubelet 在节点磁盘紧张时的完整决策链：**探测 (probe) → 镜像 GC → Pod 驱逐**，
并在逐 tick 的时间轴上把「一边清理、一边拉取新镜像」的竞争跑出来。核心原则是
**所有回收量都从实际引用计数算出，而不是按被删对象的账面大小估算**。

## 为什么需要这个模型

节点磁盘上，镜像的只读层是按 digest 内容寻址、被多个镜像/容器共享的：

- 删除一个未使用镜像，只有「没有任何其他引用」的层才真正释放，
  `crictl images` 里的逻辑大小与实际回收量可能差出几个 GiB；
- 驱逐一个 Pod 也一样：它的可写层和 emptyDir 一定释放，但只读层若还被
  别的镜像或容器引用，一个字节都不会回来；
- 因此「先回收镜像还是先驱逐」不能靠账面大小拍脑袋，必须模拟引用关系。

本模型把这些规则显式建出来，并让回收循环在**到达恢复线的瞬间立刻停止**，
避免为已经缓解的压力继续驱逐 Pod。

## 目录结构

```
disksim/
  disk/
    model.py     # Disk / Image / Layer / Pod / Container，引用计数与回收原语
    probe.py     # Thresholds（硬触发线 + 恢复线）与 DiskProbe
  eviction/
    gc.py        # ImageGC、Evictor、ReclaimLoop（探测→GC→驱逐）
  sim/
    simulator.py # tick 驱动的事件循环，拉取/写入与清理并发推进
    scenario.py  # JSON 场景加载器
scenarios/       # 两个可直接运行的示例场景
tests/           # 28 个 unittest 用例（纯标准库）
disksim_cli.py   # 命令行入口
run_tests.py     # 测试入口（兼容 python3 -I）
```

## 运行

```bash
# 测试（-I 隔离模式，忽略环境变量里的 PYTHONPATH 等）
python3 -I run_tests.py

# 场景时间轴
python3 -I disksim_cli.py scenarios/node_pressure.json
python3 -I disksim_cli.py scenarios/shared_layers.json --summary
```

## 模型语义

### 1. 磁盘与引用计数（`disk/model.py`）

- `Layer(digest, size)`：只读层，digest 是身份；物理字节按 digest 去重，
  磁盘上只存一份。
- 每个层维护一个**带命名空间的引用集合**：`image:<name>` 与
  `pod:<uid>:<container>`，避免镜像名和 Pod uid 字符串撞车。
- `Disk.pull()` 只拉本地缺失的层，返回**实际拉取字节数**；空间不足抛
  `DiskFullError` 且不落任何东西（原子失败）。
- `Disk.remove_image()` / `evict_pod()` 删除引用，引用计数归零的层才真正
  释放，返回值即**实际回收字节数**。
- `preview_remove_image()` / `preview_evict()` 在不动磁盘的前提下预演回收量，
  供规划器排序使用（测试保证预演值与真实执行一致）。
- 容器在创建时快照自己的层 digest：即使镜像 tag 先被 GC，容器仍然钉住这些层，
  驱逐时仍能正确释放。
- DaemonSet Pod 不进入可驱逐集合（与 kubelet 一致）。

### 2. 两条阈值线（`disk/probe.py`）

- `hard_available`：硬触发线（可用字节低于它 → `PRESSURE`）。
- `reclaim_goal`：恢复线，必须 ≥ 硬线；回收循环只有把可用空间恢复到这条线
  才能停。两条线分开是因为停在硬线上，下一次写入会立刻再次触发。
- 阈值可用百分比（占 `capacity - reserved`）或绝对字节表示。
- 三态：`NONE` / `RECLAIMING`（硬线与恢复线之间）/ `PRESSURE`。

### 3. 回收顺序（`eviction/gc.py`）

`ReclaimLoop.run_once()` 严格按 kubelet 的成本顺序：

1. **镜像 GC（非破坏性优先）**：候选 = 没有任何运行容器引用且未 pinned 的镜像；
   按「实际可回收物理字节」从大到小删（共享层场景下按逻辑大小排序会被误导）；
   每删一个就重新探测，到达恢复线立即返回。
2. **Pod 驱逐（兜底）**：GC 仍补不上缺口时才启动。DaemonSet 豁免；其余按
   `eviction_rank`（模拟 QoS：BestEffort < Burstable < Guaranteed）、同级按
   实际回收量排序；**每驱逐一个就重新探测，到达恢复线立刻停止**。
- 每个 `ReclaimAction` 同时记录逻辑大小与实际回收量，报告里能直接看到
  「账上声称 X，共享层占住 Y，实际回收 Z」。

### 4. 并发模拟（`sim/simulator.py`）

每个 tick：

1. 先应用本 tick 的事件（`pull` / `grow` 写入增长 / 后续可扩展 `add_pod`）；
2. 探测；
3. 只有越线才跑一次 `ReclaimLoop`；
4. 再探测，恢复线是硬性停止条件。

拉取事件可标 `optional: true`：空间不足时记为失败（对应
`ImagePullBackOff`，时间轴显示 `FAIL`）而不是中断整场模拟。

## 示例场景要点

- `scenarios/node_pressure.json`：写入增长触发 `PRESSURE` → GC 先回收一个
  独占层镜像（700MiB）→ 缺口仍在，驱逐一个 rank=0 的 BestEffort Pod →
  恢复线达成，同节点其他 Pod（含 DaemonSet）原样保留；下一个 tick 的新镜像
  拉取因共享层只拉 2.0GiB 而顺利完成。
- `scenarios/shared_layers.json`：一个逻辑大小 4.3GiB 的镜像被 GC 时只释放
  1.8GiB（2.5GiB 共享层被运行容器钉住），输出里明确展示账面与实际的差额，
  且无需任何驱逐即回到恢复线。
