# simwire — 本地无线时隙模拟器

一个**只在本机运行、零第三方依赖**（Python 3.11 标准库）的离散时隙（TDMA）无线模拟器。
核心场景：两个发送端 `A`、`B` 彼此听不见（无 `A-B` 邻居边，隐藏终端），却共用同一个接收端 `R`；
邻居拓扑变化后，原先安全复用的时隙可能变成碰撞窗口。支持在**固定规划**与**邻居协商**之间切换，
对每次重排记录**可碰撞窗口**，并用安全监视器验证：**旧安排尚未过期时，同一接收端不会被同时安排给两个发送者**。
所有结论都用逐帧台账（per-frame ledger）核对吞吐、超时与丢失。

## 快速开始

```bash
python3 run_sim.py verify     # 运行 7 个确定性小拓扑核对场景，打印逐帧表并断言期望数字
python3 run_sim.py demo        # 运行完整叙事（模式切换/拓扑翻转/租约重叠/反例），写出 results/
python3 run_sim.py run --scenario R1 --mode negotiate   # 单场景：V1 V2 V3 R1 M1 O1 O2
python3 run_tests.py          # 运行 unittest 套件（18 个测试，含 CLI 端到端）
```

`verify` 全部断言通过时退出码为 0，否则为 1。产物：

- `results/verify_output.txt` / `demo_output.txt`：人类可读的逐帧报告与窗口记录
- `results/verify_report.json` / `demo_report.json`：完整结构化结果（记录、窗口、逐帧、逐时隙 trace、监视器违规）
- `results/csv/*_frames.csv`：逐帧指标；`results/csv/*_slots.csv`：逐时隙发射/碰撞/丢弃/采纳明细

## 代码结构

| 文件 | 职责 |
| --- | --- |
| `simwire/core.py` | 时隙/帧时间、`Topology` 邻居干扰图、`Packet/Arrival`、`Grant/Arrangement`（带租约）、`CollisionWindow/ReconfigRecord/DoubleBooking`、`FrameResult/SlotTrace` |
| `simwire/schedule.py` | `FixedPlanner`（冲突图贪心相位放置，支持空间复用）、`NegotiationScheduler`（CLAIM 邻居交换 + 确定性提交/拒绝重试，带协商 transcript）、`GreedyScheduler`（无协调自主复用，反例）；碰撞窗口分析器；`SafetyMonitor`；跨代静态冲突检查 |
| `simwire/engine.py` | 逐时隙引擎：事件队列、拓扑更新、重排/采纳（barrier / 租约重叠 + 错峰采纳）、PHY 冲突判定、FIFO 队列、TTL 超时、逐帧汇总、窗口事后标注、指标 |
| `simwire/scenarios.py` | 7 个脚本化小拓扑场景及手工核算的 `Expected` |
| `simwire/report.py` | 逐帧表格、期望核对、JSON/CSV 导出、核算恒等式 |
| `run_sim.py` / `run_tests.py` | CLI 与测试入口 |
| `tests/test_simwire.py` | 精确数值、窗口预测↔实现、不变量随机性质测试、反例检测、CLI 子进程测试 |

## 模型语义（数字可手工核对的前提）

- **时间**：最小单位 slot（整数），`FRAME_SLOTS = 8` 为一帧；`phase = t % 8`，`frame = t // 8`。
- **拓扑即干扰关系**：无向边表示“能听见/信号会干扰”。时隙 `t` 中一次 `s→r` 发射失败当且仅当存在另一并发发射 `s'→r'` 满足
  `r' == r`（同一接收端，必然冲突）**或** `topo.interferes(s', r)`（邻居图中有 `s'–r` 边）。
- **包生命周期**：包在到达时隙开始时入队，占 1 个时隙；`ttl` 给出存活时隙数，最后可发送时隙为 `born + ttl - 1`，
  该时隙结束仍在队列则计 **timeout** 丢弃；碰撞的包计 **collision loss** 并立即移除（本模拟器不做重传，便于逐帧核对）。
- **安排（Arrangement）**：`Grant(phase, receiver, sender)` 按帧周期重复；租约区间 `[valid_from, expires_at)`（右端排他）。
  引擎为每个发送者维护“当前实际采纳的安排”，因此可以建模重排期间不同节点处于不同安排世代。
- **切换方式**：
  - `barrier`：重排在帧边界生效，旧租约恰在该边界结束，两代区间不重叠、全体原子切换（两种正式模式的默认）。
  - `overlap_compatible`：新租约立即生效、旧租约继续有效；新计划必须保持重叠期内 `(接收端, 相位)→发送者` 的属主一致，
    并可配错峰采纳延迟——即使混合执行也安全。
  - `overlap_unsafe`：故意的不兼容重叠，用于验证监视器与窗口分析能抓到问题。

## 每次重排记录什么

每个重排事件产生一条 `ReconfigRecord`：触发原因（`initial / topology_change / mode_switch / refresh`）、
模式前后、拓扑边集前后、新旧安排 ID、切换方式与重叠区间、协商 transcript，以及 `collision_windows`。
每个 `CollisionWindow` 记录：

- `kind`：`same_receiver_double_booking`（同一接收端被两个发送者预约）、`topology_interference_reuse`
  （拓扑变化使跨接收端的旧复用变为干扰）、`transition_mixed_generation`（新旧租约重叠的混合世代暴露）、`schedule_conflict`；
- `conflict_slots`：按当前拓扑与安排/安排并集**预测**会冲突的具体全局时隙；
- `realized_slots / realized_packets_lost`：仿真结束后用逐时隙 trace 回填的**实际**碰撞。

窗口分析有三个来源：① 拓扑已变但旧安排尚未被替换的**暴露窗口**；② 租约重叠期新旧安排并集的**过渡窗口**；
③ 新计划自身的冲突窗口（安全调度器应为空，贪心反例非空）。

## 安全不变量与验证

1. **运行时不变量**（`SafetyMonitor`，每个时隙检查实际采纳的安排）：对任意时隙 `t` 和接收端 `r`，
   同一相位 `k=t mod 8` 上，不得有两个不同发送者的生效安排都预约 `r`。违规即记录 `DoubleBooking` 并进入逐帧 `db_slots`。
2. **切换静态检查**（`transition_static_violations`）：旧租约未过期的重叠区间内，新旧安排对同一 `(r, phase)`
   若给出不同属主，即判为潜在双预约。
3. **核算恒等式**（测试与 `verify` 都检查）：
   `arrived = delivered + collision_loss + timeout_loss + still_queued`，且 `transmitted = delivered + collision_loss`。

`tests/test_simwire.py` 中还有 40 个随机脚本（随机拓扑边、随机重排时刻/模式切换/需求/负载/TTL）的性质测试：
所有 `fixed/negotiate + barrier` 脚本监视器零违规；10 个贪心脚本全部被监视器抓到且确有碰撞损失。

## 小拓扑逐帧核对结果（`python3 run_sim.py verify` 实测）

| 场景 | 拓扑/脚本要点 | 到达 | 交付 | 碰撞丢失 | 超时 | 运行时双预约 | 结论 |
| --- | --- | --- | --- | --- | --- | --- | --- |
| **V1 fixed-happy** | A/B 听不见、共享 R；每端 1 包/帧；固定计划 A={0,2}、B={1,3}；8 帧 | 16 | **16** | 0 | 0 | 0 | PASS |
| **V2 overload-timeout** | 每端每帧突发 2 包但只有 1 相位/帧（A@0、B@1），ttl=8；4 帧 | 16 | **8** | 0 | **8** | 0 | PASS；超时槽位恰为 `[7,15,23,31]`（每槽 A/B 各 1） |
| **V3 greedy-collision** | 贪心策略让 A、B 都用相位 0；4 帧 | 8 | 0 | **8** | 0 | **4** | PASS；碰撞槽 `[0,8,16,24]`，预测窗口与实际完全一致 |
| **R1 reuse-flip** | 初态 T0：A→R1、B→R2 无交叉边，相位 0 安全复用；t=16 增加交叉干扰边；t=32 邻居协商重排为 A@0、B@1；6 帧 | 12 | **8** | **4** | 0 | 0 | PASS；帧 0–1 各交付 2，帧 2–3 在槽 16/24 各撞丢 2 包，帧 4–5 各交付 2；暴露窗口 `[16,24]` 全部实现 |
| **M1 mode-switch** | 12 帧共享 R；t=32 增加 A–B 可听边并重算固定计划；t=48 切换到邻居协商（CLAIM 一轮确认 A@0/B@1） | 24 | **24** | 0 | 0 | 0 | PASS；3 条重排记录 |
| **O1 overlap-safe** | G0(A@0,B@2, 租约至 32)；t=16 发 G1 保持属主并扩容(A@0,1 / B@2,3)；A 立即采纳、B 延迟 4 槽 | 12 | **12** | 0 | 0 | 0 | PASS；静态跨代违规 0，混合采纳期安全 |
| **O2 overlap-unsafe** | 同上但 G1 把相位 0/2 属主对调；B 立即采纳新计划、A 4 槽后才切换 | 8 | **6** | **2** | 0 | **1** | PASS；静态违规 2（相位 0、2）；t=16 相位 0 实际双预约碰撞，相位 2 窗口因采纳时序未实现 |

测试套件：`python3 run_tests.py` → `Ran 18 tests ... OK`。

## 扩展自己的场景

```python
from simwire.engine import Engine, Event
from simwire.core import Topology
from simwire.scenarios import frame_boundary_arrivals
from simwire.schedule import LinkDemand

eng = Engine(
    name="my-scenario",
    topo=Topology.from_pairs(["A-R", "B-R"]),
    arrivals=frame_boundary_arrivals([("A", "R"), ("B", "R")], 1, 10, ttl=16),
    events=[Event(at=0, kind="reconfig", trigger="initial", mode="negotiate"),
            Event(at=40, kind="topo", edges=["A-R", "B-R", "A-B"]),
            Event(at=48, kind="reconfig", trigger="topology_change",
                  mode="negotiate", handover="barrier", exposure_since=40)],
    demands=[LinkDemand("A", "R", 1), LinkDemand("B", "R", 1)],
    horizon=80, mode="negotiate",
)
eng.run()
print(eng.metrics())
```

自定义调度器只需实现 `Scheduler.plan(ctx) -> Arrangement`（参考 `simwire/schedule.py`）。
整个模拟器不发起任何网络连接，可在离线环境运行。
