# 链路追踪尾部采样演练台（Tail-Based Sampling Workbench）

一个**零第三方依赖**（仅用 Python 3.11 标准库：`http.server` + `sqlite3` + 原生 JS）的本地 Web
演练台，用来演示分布式追踪中「尾部采样（tail-based sampling）」的完整决策过程。

## 它解决什么问题

值班员可以：

1. 手工（或通过演示按钮）提交带时间戳的 trace / span；
2. 配置**收集窗口**、**慢请求阈值**和**每个服务的保留配额**；
3. 观察系统在窗口结束后按**完整链路**（而不是单个 span）决定保留还是丢弃；
4. 观察**错误 / 超时链路优先**、慢请求其次、普通链路最后的排序；
5. 验证跨多个服务的链路必须**同时满足所有相关服务配额**——任一服务配额耗尽，
   整条链路（全部 span）一起丢弃，**绝不部分导出**；
6. 在**宽限期**内投递迟到 span，观察尚未导出的决策如何被翻转；已导出的链路
   **不会重复导出**，最终保留结果也不会突破任何配额；
7. 页面逐条展示每条链路的**保留 / 丢弃 / 等待原因**以及各服务**配额占用**；
8. 所有状态持久化在 SQLite，**重启后可继续未完成的窗口**。

## 目录结构

```
.
├── app/
│   ├── __init__.py
│   ├── server.py            # HTTP 路由、窗口生命周期、API、静态文件服务
│   ├── sampler.py           # 纯函数：链路聚合 + 优先级 + 配额分配决策
│   ├── estimate.py          # 纯函数：前置依赖校验 + 提速前后完工时刻对比
│   ├── storage.py           # SQLite 持久层（窗口/配额/span/前置说明/导出记录）
│   ├── demo.py              # 四个一键演示场景
│   └── static/              # 单页前端（index.html / app.js / styles.css）
├── tests/
│   ├── test_sampler.py      # 15 项端到端单测（假时钟，确定性）
│   ├── test_estimate.py     # 15 项提速试算单测（并行汇合/跨窗口/异常暂停）
│   └── smoke_http.py        # 对真实运行服务的 44 项 HTTP 冒烟检查
├── run.py                   # 入口（自带 sys.path 处理，支持 python -I）
├── Dockerfile               # python:3.11-slim，无需 pip install
├── docker-compose.yml       # 一条命令起服务，SQLite 挂在命名卷
└── requirements.txt         # 故意为空：运行期零第三方依赖
```

## 用 Docker Compose 启动

```bash
docker compose up --build
# 打开浏览器
#   http://localhost:8080
```

数据写入命名卷 `tracing-data`（容器内 `/data/tracing.db`）。停止再启动
（`docker compose down` 后重新 `up`，只要不删卷）后，未关闭的窗口、已收
span、配额和导出记录都会恢复。

不使用 Docker 直接本地运行：

```bash
DB_PATH=./data/tracing.db PORT=8080 python3 -I run.py
```

## 采样规则（与代码一一对应）

| 规则 | 实现位置 |
| --- | --- |
| 按 `trace_id` 把乱序 span 聚合成完整链路，延迟按时间戳重算 | `sampler.build_traces` / `Trace.latency_ms` |
| 优先级：错误/超时 tier0 → 慢请求 tier1 → 普通 tier2，同 tier 按开始时间 | `sampler.evaluate_window` 排序键 |
| 每条保留链路占用其**每个**经过服务的 1 个配额槽 | 同上，接受时原子扣减全部相关服务 |
| 任一服务槽位不足 → 整条链路 `drop_quota`，不导出任何 span | `blocking` 分支 |
| 配额是硬上限：错误链路在配额满时一样丢弃，原因里明确说明 | 同上（高优先丢弃时附加说明文案） |
| 宽限期内迟到 span 可改变**暂定**决策；关闭后才最终落库 | `tentative_evaluation` + `_finalize_locked` |
| 已导出链路幂等：重新结束窗口不产生重复导出，且仍占用配额 | `exports` 表主键 `(window_id, trace_id)` + 已导出槽位恢复 |
| 重启恢复未完成窗口 | 全部状态在 SQLite；`AppState` 重建后 `advance()` 自动补关闭 |

窗口三个阶段（页面顶部有进度条）：

- `collecting` 收集中：正常接收 span，展示「暂定」保留/丢弃；
- `grace` 宽限期：仍可接收时间戳合法的迟到 span，决策可能被翻转；
- `closed` 已关闭并导出：拒绝新 span，导出记录固定，不可重复导出。

## 五个一键演示场景

| 按钮 | 演练点 |
| --- | --- |
| 乱序 span | s3→s1→s2 乱序投递，窗口结束后按时间戳重建完整链路并重算延迟 |
| 宽限期迟到错误 | 普通链路在宽限期内收到一个迟到的错误 span，优先级翻转并抢到配额 |
| 配额耗尽 | payment/orders 配额仅 1，错误链路抢占唯一保留位，其余整条丢弃 |
| 跨服务配额联动 | 链路经过配额为 0 的 inventory，整条丢弃；不经过它的链路正常保留 |
| 并行汇合提速试算 | 装载带前置依赖的 T-speedup，供「提速试算」直接对比前后完工时刻 |

页面上还有「立即结束并导出」「模拟进程重启（从 SQLite 恢复）」「清空全部数据」。

## 提速试算（估算一次慢任务能提前多久结束）

### 前置依赖说明

`POST /api/spans` 新增**可选**字段 `prerequisites`（span_id 字符串数组）：

| 提交方式 | 含义 |
| --- | --- |
| 不提交 `prerequisites` | **说明缺失**：无法判断独立还是依赖，估算会暂停并指出该 span |
| `"prerequisites": []` | 显式声明**独立启动** |
| `"prerequisites": ["A","B"]` | 必须等 A、B **全部结束**后才能开始 |

前置说明单独存放在 `span_declarations` 表。已经收到 span 之后要修正说明，可只提交
`{"span_id": "...", "prerequisites": [...]}`——只写声明表，**不改写任何测量数据或导出记录**；
携带 `start_ms`/`duration_ms` 等字段会被拒绝。

### 计算规则（`app/estimate.py`）

1. 用**同一 trace_id 在全部窗口已接收的 span**估算，**包括被尾部采样丢弃的部分**；
   跨窗口补传的 span 自动合并（重复 span_id 去重并提示）。
2. 目标服务每个阶段的耗时减去所填毫秒数，**最低减到 0**（超出部分截断并提示）。
3. **独立阶段保留实测启动时刻**；依赖阶段保留「前置全部结束 → 实际启动」的间隔，
   前置变早则该间隔结束时立即启动。
4. 提速前后使用**同一份已提交 span 快照**（返回 `snapshot.fingerprint`，前后一致）。
5. 分别给出提速前、提速后**从最早启动到全部阶段结束**的耗时，以及各自决定完工时刻的依赖链。

### 何时暂停估算

返回 `status: "paused"`、不给出任何前后时刻，并在 `errors[]` 中逐项指出涉及的 span：

| 代码 | 触发条件 |
| --- | --- |
| `missing_declaration` | span 没有可用的前置说明（漏填/NULL/格式非法） |
| `missing_prerequisite` | 声明的前置 span 还没在任何窗口被收到（若曾在别的 trace 出现会提示） |
| `dependency_cycle` | 前置依赖成环（列出强连通分量中的全部 span） |
| `timing_conflict` | 实测时间戳与声明冲突：前置结束时刻晚于依赖阶段启动 |

`timing_conflict` 可用请求里的 `tolerance_ms`（非负整数，默认 0）容忍时钟偏差。
补传 span 或补前置说明后，用同一 trace_id 再查即可（页面勾选「上报/补传后自动重查」后会自动重查）。

### 页面操作

「提速试算」卡片：选一条 trace → 选服务名 → 每阶段填可省毫秒数 → 开始试算。
页面同时展示前后总耗时、提前量、两侧依赖链、时间轴和逐阶段明细（开始/结束/耗时/间隔）。
试算只读已落库快照，**试算期间仍可继续上报 span**；原采样决策与导出记录不受影响。

## 自测

```bash
# 15 项确定性单测（假时钟驱动 collecting→grace→closed 全流程）
python3 -I tests/test_sampler.py

# 15 项提速试算单测（并行汇合、截断到 0、跨窗口补传、四类异常暂停）
python3 -I tests/test_estimate.py

# HTTP 冒烟（先起服务）
DB_PATH=/tmp/smoke.db PORT=8091 python3 -I run.py &
python3 -I tests/smoke_http.py http://127.0.0.1:8091
```

覆盖：乱序 span、迟到错误翻转、配额硬上限、跨服务原子性、重启恢复、
幂等导出、关闭后拒 span、重复 span 幂等、默认配额、慢请求优先、运行中
调配额、输入校验、演示场景装载；以及提速试算的并行汇合、独立阶段启动
时刻保留、间隔保留、截断到 0、跨窗口合并、采样丢弃仍可估算、四类异常
暂停并指出 span、只补说明不改写测量、补传后重查。

## 主要 API

```
POST /api/windows                     创建窗口（collect_ms/grace_ms/slow_ms/default_quota/quotas）
POST /api/windows/<id>/quotas         运行中调整某服务配额
POST /api/windows/<id>/finalize       立即结束窗口并导出（幂等）
POST /api/spans                       提交 span（时间戳由调用方给；可选 prerequisites）
POST /api/estimates                   提速试算（trace_id/service/savings/tolerance_ms）
GET  /api/traces                      有已接收 span 的 trace_id 列表（跨全部窗口）
GET  /api/traces/estimate?trace_id=   某 trace 的阶段清单与服务（含前置说明状态）
GET  /api/window/current              当前/最近窗口的完整快照（含每条链路原因与配额占用）
GET  /api/windows/<id>                任意窗口详情（含已关闭窗口）
GET  /api/windows                     历史窗口
POST /api/demo/<name>                 演示场景：out-of-order | late-error | quota-exhausted | multi-service | speedup-parallel
POST /api/simulate-restart            关闭并重开 Storage，模拟进程重启
POST /api/reset                       清空全部数据
```
