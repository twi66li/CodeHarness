# CodeHarness

[![CI](https://github.com/twi66li/CodeHarness/actions/workflows/ci.yml/badge.svg)](https://github.com/twi66li/CodeHarness/actions/workflows/ci.yml)

使用纯 Python 标准库实现的可扩展编码 Agent 运行时与独立评测底座。要求 Python 3.11+，运行时零第三方依赖。

[English](README.en.md) · [工作台使用指南](#工作台使用指南)

## 核心特性

- **本地工作台**支持会话回放、代码审查、Python 影响分析、测试与计划管理。通过插件中心授权本地 MCP 工具，在任务中心安排执行顺序并查看主任务与只读子任务的协作记录。
- **统一执行循环与预算治理**：主任务与只读探索子任务共享执行循环和请求 / Token / 时间三维预算；内置 EMA 动态 Token 校准器、429/5xx 分类错误与退避重试、输出截断恢复、连续重复操作 `stalled` 熔断，以及 `ModelPool` 多模型额度台账与耗尽自动切换。
- **双协议与流式交互**：原生适配 OpenAI Chat Completions 兼容接口与 Anthropic Messages 协议，支持 SSE 流式输出（含 `reasoning_content` 与 `reasoning_effort`）及墙钟超时强制中断（防心跳挂死）；同时提供本地交互式 `chat` 模式（支持 `/compact`、`/tree`、`/fork`、`/switch`、`/model`、`!命令` 及内置插件斜杠命令）与无头批处理 `run` / `resume` 模式，并支持精简 4 工具 `pi` 模式。
- **工具门控与可选 Docker 沙箱**：工作区路径边界校验与敏感凭据文件过滤、Hooks 不可绕过的 `Policy` 权限门控、测试子进程环境变量白名单、Git Worktree 隔离（`--isolate`），以及可选 `--sandbox docker` 断网限资源临时容器执行环境（过滤敏感文件、会话库与符号链接的隔离副本挂载、指纹校验原子回写，并在恢复/分叉时自动沿用配置）。
- **代码导航、稳健编辑与多格式补丁**：内置 Python AST 符号导航工具（`outline_file`、`read_symbol`、`find_references`、`check_syntax`）；编辑校验流式 SHA-256 乐观锁并兼容 Windows CRLF / UTF-8 BOM；写入或编辑 `.py` 文件附带非阻塞 AST 语法诊断；同批只读工具并发执行、写操作串行；`apply_patch` 兼容统一 diff 与 OpenAI 补丁格式，全校验后写入并在失败时回滚。
- **事件溯源、崩溃恢复与全链路观测**：SQLite（WAL）追加事件日志配合内容寻址去重与差量文件检查点；中断恢复（`repair_pending`）绝不自动重放结果未知的写操作；全链路按 `session_id`、`turn`、`call_id` 关联 Token 用量、缓存命中（`cached_tokens`）与精确单次耗时（`duration_ms`），支持 `trace --timeline` 审计回放。
- **上下文工程、三层记忆与扩展系统**：保持 `system` 前缀稳定、按 4 回合步长推进历史压缩保护 Prompt Cache，超长工具输出自动归档至 `artifact` 分页读取；支持 `AGENTS.md` 规则、`SKILL.md` 按需加载、L1 置顶 / L2 SQLite FTS5+TTL / L3 Markdown 三层记忆，以及 `ExtensionAPI` 插件与生命周期钩子。
- **独立评测体系**：内置工作区外独立验收业务基准（`core` / `full` / `multi` / `large`，支持同模型配对与 bootstrap 95% 置信区间统计）及真实开源仓库（`pluggy` / `packaging` / `click`）12 Fix + 8 Review 评测套件。

## 系统架构

```mermaid
flowchart LR
    CLI["cli.py<br/>gui / chat / run / resume / demo / sessions / trace"] --> Agent
    GUI["gui.py / web<br/>会话回放 · 任务队列 · Agent 协作"] --> Agent
    GUI --> Plugins["plugins.py / mcp.py<br/>插件开关 · stdio 工具授权"]
    Plugins --> Reg
    Bench["benchmark.py / eval_oss.py<br/>业务夹具与真实开源仓库评测"] --> Agent
    Bench --> Accept["工作区外独立验收<br/>unittest / pytest / LLM Judge"]

    subgraph Agent["runtime.Agent 统一执行循环"]
        direction TB
        Budget["请求 / Token / 时间预算 + EMA 校准"] --> Prepare["Context.prepare<br/>稳定前缀 · 步长压缩 · 钩子注入"]
        Prepare --> Call["Model.complete<br/>流式输出 · 有限重试 · 截断恢复"]
        Call --> Batch["工具批次执行<br/>只读并发 · 写入串行 · 死循环检测"]
        Batch --> Check["差量 checkpoint / verification"]
        Check --> Budget
    end

    Call --> Model["models.py / model_pool.py<br/>OpenAI · Anthropic · 额度池"]
    Prepare --> Ctx["context.py / memory.py<br/>AGENTS.md · Skills · L1/L2/L3 记忆"]
    Batch --> Reg["tools.Registry / extensions.py<br/>schema 校验 → before 钩子 → Policy → 执行 → after 钩子"]
    Reg --> WS["tools.Workspace / patches.py<br/>路径边界 · 凭据过滤 · 符号导航 · SHA-256 · apply_patch"]
    Reg --> Exec["LocalExecutor / sandbox.DockerExecutor<br/>本机进程 或 过滤副本断网限资源容器"]
    Batch -- delegate --> Child["只读子任务<br/>独立上下文 · 共享预算 · ≤6 请求"]
    Agent --> Store[("store.Store · SQLite WAL<br/>sessions · blobs 去重 · 差量快照 · artifacts · 分支树")]
    Store -. resume / fork / repair_pending .-> Agent
```

| 模块 | 职责 |
| --- | --- |
| `runtime.py` | 统一执行循环、三维预算与重试、截断恢复、死循环检测（`stalled`）、只读工具并发、轮次与耗时埋点 |
| `models.py` / `model_pool.py` | OpenAI Chat Completions 与 Anthropic Messages 协议适配、SSE 流式与墙钟超时强断、错误分类脱敏、模型额度台账与自动切换 |
| `tools.py` / `patches.py` / `workspace_files.py` / `sandbox.py` | 路径边界与共享凭据过滤、流式 SHA-256、`Policy` 权限门控、文件/正则搜索/Python 符号导航/Git/测试/`bash`/`apply_patch`、本机与 Docker 副本沙箱执行器 |
| `context.py` / `tokens.py` | 系统提示、`AGENTS.md` 与 `SKILL.md` 按需加载、稳定前缀历史压缩、Token 估算与 EMA 校准 |
| `store.py` | SQLite（WAL）追加事件、`blobs` 内容寻址去重、差量检查点、产物分页、`repair_pending` 恢复与会话分支树 |
| `extensions.py` / `memory.py` | `ExtensionAPI` 生命周期钩子与插件加载、L1 置顶 / L2 SQLite FTS5+TTL / L3 Markdown 三层会话记忆 |
| `cli.py` | `gui` / `chat` / `run` / `resume` / `demo` / `sessions` / `trace` 命令行入口、Git Worktree 隔离 |
| `gui.py` / `web/` | 本机 HTTP 服务、会话管理与回放、协作树、持久化串行队列 |
| `review.py` / `impact.py` / `testing.py` / `planning.py` | 缺陷复核、Python 调用关系分析、测试选择与执行、会话计划 |
| `plugins.py` / `mcp.py` | 插件启停、本地 stdio 服务发现与逐项授权 |
| `benchmark.py` / `benchmark_tasks.py` / `benchmark_large.py` | 内置 19 题独立验收业务基准、委派消融与同模型配对统计比较 |
| `eval_oss.py` / `eval_oss_tasks.json` | 真实开源仓库 Issue/PR 评测套件（12 Fix F2P/P2P 验收 + 8 Review LLM-as-a-Judge） |

## 快速开始

### 1. 离线体验与测试

```powershell
# 离线演示：在新建目录演示 只读委派 → 定位 → 失败测试 → 修改 → 验证（不调用真实 AI）
python -m codeharness demo

# 运行单元测试
python -m unittest discover -s tests -v

# 运行完整离线回归（单元测试 + 19 个参考夹具 + 离线 demo）
python -B scripts/regress.py --tag local
```

> 若在禁止本地回环连接的环境中运行测试，可设置 `$env:CODEHARNESS_SKIP_LOOPBACK='1'` 或传入 `--skip-loopback` 跳过 `test_transport_cli` 中的 6 项本地 HTTP 传输集成测试。

### 2. 配置模型接口

将 `.env.example` 复制为本地 `.env`（已被 `.gitignore` 忽略，勿提交凭据）：

- **OpenAI Chat Completions 兼容接口**：配置 `CODEHARNESS_BASE_URL`、`CODEHARNESS_API_KEY`、`CODEHARNESS_MODEL`（亦兼容 `OPENAI_*` 或成对的 `DASHSCOPE_BASE_URL` / `DASHSCOPE_API_KEY`）。
- **Anthropic Messages 原生接口**：配置 `ANTHROPIC_API_KEY`、`ANTHROPIC_MODEL`（可选 `ANTHROPIC_BASE_URL`），并在命令中传入 `--provider anthropic`。

### 3. 无头任务模式（`run` / `resume`）

```powershell
# 基础运行（默认对写入与执行逐次询问；非交互环境需显式授权）
python -m codeharness run "修复折扣计算并运行测试验证" --workspace D:/your/repo --env-file .env --allow-write --allow-exec

# 在独立 Git worktree 中修改，保持原工作区干净
python -m codeharness run "重构订单校验逻辑" --workspace D:/your/repo --env-file .env --isolate --allow-write --allow-exec

# 使用断网限资源 Docker 容器执行测试与 bash
python -m codeharness run "排查并修复失败用例" --workspace D:/your/repo --env-file .env --enable-bash --sandbox docker --sandbox-image python:3.12-slim --allow-write --allow-exec

# 恢复中断或预算耗尽的会话（先对账未完成工具调用并检查磁盘变化，不重放未知写操作）
python -m codeharness resume SESSION_ID --workspace D:/your/repo --env-file .env --allow-write --allow-exec
```

常用运行参数：
- `--tool-profile default|pi`：`default` 为完整受控工具集；`pi` 为精简 4 工具模式（`read_file`、`write_file`、`edit_file`、`bash`）。
- `--no-delegate` / `--disable-tool NAME`：关闭只读委派或禁用指定工具（如 `--disable-tool apply_patch`）。
- `--reasoning-effort low` / `--output-tokens 4096` / `--max-requests` / `--max-tokens` / `--max-seconds`：控制推理强度与三维预算。
- `--pass-env NAME`：显式向测试/命令子进程传递指定环境变量（默认走环境变量白名单，敏感变量名会触发警告）。

### 4. 本地交互开发模式（`chat`）

```powershell
python -m codeharness chat --workspace D:/your/repo --env-file .env --confirm
```

`chat` 默认开启 SSE 流式输出、`bash` 工具与本地三层记忆（可用 `--no-stream`、`--no-bash`、`--no-memory` 关闭；`--confirm` 开启写文件与命令执行前确认；`--sandbox docker` 可将命令与测试放入容器隔离运行）。

| 交互命令 | 说明 |
| --- | --- |
| `/help` · `/tools` · `/session` | 查看帮助、已启用工具列表、当前会话 ID 与实时 Token 用量 |
| `/compact [重点]` | 手动压缩较早对话并保留用户约束与最近完整回合 |
| `/tree` · `/fork [回合] [备注]` · `/switch <ID>` | 查看分支树与回合列表、从指定回合分叉新分支、切换分支（共享工作目录） |
| `/model [名称]` | 查看当前模型或热切换模型；支持 `openai:<name>` / `anthropic:<name>` 跨协议切换 |
| `/pin` · `/memory` · `/remember` | 管理 L1 会话置顶约束、L2 跨会话短期记忆与 L3 分类 Markdown 长期记忆 |
| `/context` · `/review` · `/impact` · `/test` · `/plan` · `/mcp` | 查看上下文构成，调用内置的代码审查、Python 影响分析、选测执行、会话计划与已授权 MCP 工具 |
| `!<命令>` | 在当前工作区直接执行本地 Shell 命令 |

### 5. 会话查询与全链路审计（`sessions` / `trace`）

```powershell
python -m codeharness sessions --workspace D:/your/repo
python -m codeharness trace SESSION_ID --workspace D:/your/repo --timeline
python -m codeharness trace SESSION_ID --workspace D:/your/repo --timeline --json
```

`--timeline` 按顺序输出关联 `turn`、`attempt`、`call_id`、Token 用量与单次 `duration_ms` 的精简时间线，便于排障与成本审计：

```text
2026-11-27T04:15:10+00:00  model_request  turn=1 attempt=1 model=deepseek-v4.1-flash max_tokens=4096
2026-11-27T04:15:11+00:00  usage          turn=1 input_tokens=1820 output_tokens=94 cached_tokens=1024 duration_ms=1120
2026-11-27T04:15:11+00:00  tool_started   turn=1 name=list_files call_id=call_1
2026-11-27T04:15:11+00:00  tool_finished  turn=1 name=list_files call_id=call_1 duration_ms=12 ok=True
2026-11-27T04:15:24+00:00  result         status=verified verification=passed
```

## 工作台使用指南

### 1. 启动工作台，管理和回放会话

在 CodeHarness 仓库根目录运行下面一条命令。默认工作区是当前目录，添加 `--workspace D:/your/repo` 可切换到其他项目。下文的文件路径以 CodeHarness 自身为例。

```powershell
# 无需配置模型即可浏览会话、分析 Python 文件和手动规划
python -m codeharness gui

# 配置好 .env 后，启用模型、项目记忆和测试执行
python -m codeharness gui --env-file .env --enable-memory --allow-exec
```

打开 [本地工作台](http://127.0.0.1:8765/)。端口被占用时可加 `--port 0`，访问终端打印的地址。切换启动参数前用 `Ctrl+C` 停止原服务。

- **左栏**可以新建、搜索会话和查看归档。选中会话后，用标题旁的菜单重命名、归档或恢复。
- **中栏**切换“执行回放”，拖动进度条或逐步查看已记录的工具调用。回放不会再次执行工具。从完整回答处分叉可以尝试另一种方案，分支共享工作区文件。
- **右栏**显示协作关系、Token 用量、文件差异和测试结果。窄屏可用右上角按钮展开“执行详情”。

GUI 默认关闭文件写入工具、代码执行和项目记忆。`--allow-write` 开放写入工具，`--allow-exec` 允许执行测试等项目代码。即使未开启写入工具，测试和外部程序也可能修改本机文件。

### 2. 审查变更，追踪影响

在输入框上方选择“代码审查”或“影响分析”，也可以在工作台或 `chat` 中直接发送命令。

| 命令 | 使用场景 |
| --- | --- |
| `/review` | 将相对 `HEAD` 的已跟踪变更交给模型，只读调查并逐项复核候选缺陷。包含已暂存和未暂存的改动，新文件需先暂存。 |
| `/review codeharness/runtime.py` | 只审查指定路径的变更。差异过大时可用文件或目录缩小范围。 |
| `/impact` | 从当前 Git 变更出发，在本地分析 Python 符号、调用方和相关测试。 |
| `/impact codeharness/runtime.py` | 即使文件没有改动也可分析。静态分析可能遗漏动态调用，不调用模型，也不执行测试。 |

### 3. 选择测试，跟踪计划

发送 `/test` 预览根据变更推荐的测试。也可以发送 `/test tests/test_gui.py` 预览指定文件，再用 `/test run tests/test_gui.py` 执行。默认使用 `unittest`，已安装 pytest 时可用 `/test run pytest tests/test_gui.py`。执行需要授权，多个目标按顺序运行，首次失败即停止。

在同一会话中逐行发送以下命令即可离线管理计划。配置模型后，也可以直接发送 `/plan 改进工作台的会话搜索` 让模型拆解目标。

```text
/plan list 复现问题 | 修改实现 | 运行回归测试
/plan start 1
/plan done 1
/plan
```

`/plan add 补充边界用例` 可追加步骤，`/plan todo 1` 可将第 1 步改回待办。更新计划只记录进度，需要自动执行的任务请加入“任务中心”。

### 4. 检查上下文，管理项目记忆

打开“上下文”查看消息组成、已加载的规则与技能，以及上次模型请求引用的记忆。需要缩短历史时，填写希望保留的重点并选择“压缩上下文”。在 `chat` 中可用 `/context` 和 `/compact 保留失败用例`。

使用 `--enable-memory` 启动 GUI 后，在“项目记忆”里搜索、添加或移除记录。**会话置顶**保存当前会话约束，**短期记忆**可跨会话使用并设置过期时间，**长期记忆**按类别写入 Markdown。启用后会自动保存改动摘要，相关记忆可能随之后的请求发送给模型，请勿存入凭据。

### 5. 管理插件，接入本地 MCP 工具

打开“插件中心 → 项目插件”切换内置功能和启动时通过 `--plugin` 指定的 Python 扩展。要体验本地 stdio 工具，可使用仓库中的[示例配置](examples/mcp_demo.json)和[离线服务](examples/mcp_demo.py)，无需模型。

```powershell
python -m codeharness gui --allow-exec --mcp-config examples/mcp_demo.json
```

1. 在“插件中心 → MCP 工具”找到 `demo`，点击“连接并发现”。
2. 查看参数说明，仅开启 `add`。在主会话发送 `/mcp` 查看已授权工具。
3. 发送 `/mcp mcp__demo__add {"a":19,"b":23}`，应返回 `42`。可在同一面板撤销授权。

MCP 需要本地执行环境、默认工具集和 `--allow-exec`。发现和调用都会启动本机程序，授权后主会话模型可以直接调用该工具。只加载可信配置，勿将密钥写入示例文件。

### 6. 调度任务，查看 Agent 协作

打开“任务中心”，先点“暂停排队任务”，再逐项填写目标并加入队列。用箭头调整顺序，或取消待执行项。点击“恢复执行”后，每项新建一个会话，在同一工作台内串行运行。暂停不打断当前任务，点击“停止”才会请求中断。任务未成功完成或服务重启后，剩余任务保留在队列中，需手动恢复。

配置模型并启用委派后，可为普通任务填写“先委派只读调查”。例如主任务填写“总结测试失败时的处理流程”，调查目标填写“在 codeharness/testing.py 中定位停止条件”。在“执行详情 → Agent 协作”点击主任务或子任务可查看各自的工具记录、请求数和 Token 用量。子任务与主任务共享预算，下方总用量已包含子任务。

## 扩展、Skills 与模型额度池

- **项目规则与按需 Skills**：仓库根目录 `AGENTS.md` 自动注入为项目规则；`.codeharness/skills/<name>/SKILL.md` 支持 YAML frontmatter 中的 `description`，初始仅暴露索引，模型按需调用 `load_skill` 后以独立消息注入正文（工作区无 Skill 时不注册工具，零额外 Token 占用）。
- **Python 扩展与钩子**：可通过 `--plugin <file.py>` 加载扩展，或在 `chat` 中传 `--discover-extensions` 加载 `.codeharness/extensions/*.py`。支持 `setup(api)` 注册工具、斜杠命令与 6 个生命周期钩子（`before_tool`、`after_tool`、`before_context`、`before_compact` 等），同时兼容旧版 `register(registry)`。内置示例见 [examples/line_count.py](examples/line_count.py) 与 [examples/bash_guard.py](examples/bash_guard.py)。
- **模型额度池（`ModelPool`）**：复制 `models.example.json` 至 `.codeharness/models.json`，执行 `python -m codeharness.model_pool status` 查看剩余额度；在 `run`、`resume` 或 `benchmark` 中传入 `--model-pool .codeharness/models.json --models m1,m2` 即可按台账记账并在额度耗尽时自动切换可用模型。

## 独立评测体系与基准结果

CodeHarness 将 Agent 工作区内的自测状态（`verified`）与工作区外独立验收严格分离，提供两套可复现评测工具：

### 1. 内置业务基准（`codeharness.benchmark`）

包含 19 个可复现的标准库 Python 业务夹具，验收脚本位于工作区之外：
- `core`（5 题）与 `full`（12 题）：覆盖折扣、分页、库存、配置合并、Decimal 发票、日期报表、CSV 导入、去重、退避、搜索、运费、指标统计；
- `multi`（3 题）：订单结算管线、多租户 RBAC 网关、财务幂等对账，每题 11 个文件、需跨 3 个模块联动修复；
- `large`（4 题）：固定种子生成的大仓库任务，包含长业务模块与同名历史实现。

```powershell
# 离线验证全部 19 个参考夹具（0 模型调用）
python -m codeharness.benchmark --mode fixtures --suite full
python -m codeharness.benchmark --mode fixtures --suite multi
python -m codeharness.benchmark --mode fixtures --suite large

# 使用真实模型评测并输出报告（保存至 .codeharness/benchmarks/<id>/report.json）
python -m codeharness.benchmark --mode model --suite core --model <model> --env-file .env --allow-exec --output-tokens 4096 --total-requests 60 --total-tokens 120000

# 配对统计比较（按同模型/任务/轮次给出成功率差、bootstrap 95% 置信区间及请求/Token 差中位数）
python -m codeharness.benchmark compare --baseline baseline/report.json --treatment treatment/report.json
```

### 2. 真实开源仓库评测（`codeharness.eval_oss`）

基于 `pytest-dev/pluggy`、`pypa/packaging`、`pallets/click` 构建 12 道真实 Bug Fix（仅提取 Agent 的 `src/**/*.py` 源码补丁到干净独立 worktree 再叠加隐藏 `test_patch` 校验 FAIL_TO_PASS 与 PASS_TO_PASS）与 8 道真实缺陷 PR Review（只读调查 + 候选缺陷逐项复核，以事后真实修复为 Ground Truth，使用 LLM-as-a-Judge 严格校验结构并评测 Precision / Recall / 端到端 Recall / F1）：

```powershell
# 离线黄金基线门禁校验（校验全部 12 Fix + 8 Review 夹具合法性，0 Token）
python -m codeharness.eval_oss validate

# 运行真实模型 Fix / Review 评测
python -m codeharness.eval_oss run-fix --env-file .env --enable-bash
python -m codeharness.eval_oss run-review --env-file .env
```

### 基准测试结果汇总

| 评测维度 | 范围 / 模型 | 实测结果 |
| --- | --- | --- |
| 单元测试与契约回归 | 离线全量（含崩溃恢复、沙箱、工作台与插件流程） | **223/225 通过**（2 跳过：符号链接权限与默认关闭的规模测试）；CI 覆盖 Ubuntu / Windows × Python 3.11～3.13（6 矩阵全绿） |
| 内置参考夹具独立验收 | `full` 12 + `multi` 3 + `large` 4 | **19/19 通过**（初始断言必败、参考实现全过，0 次模型调用） |
| 真实多格式补丁回放语料 | 27 条真实补丁样本 | **27/27 应用通过**，80 次写入 Python 文件 `ast.parse` 语法检查全通过 |
| 内置业务基准（`core` / `multi`） | `glm-5.3`（`low`, 4096） / `deepseek-v4.1-flash` | `glm-5.3`：`core` 4/5、`multi` **3/3**（22 请求、62,579 Token、0 模型错误）；`deepseek-v4.1-flash`：`core` **5/5**、`multi` **6/6**（2 轮重复） |
| 真实开源仓库 Fix | `pluggy` / `packaging` / `click`（12 题，`deepseek-v4.1-flash`） | 解决 **10/12（83.3%）**；FAIL_TO_PASS **67/73（91.8%）**；PASS_TO_PASS **6,797/6,797（100.0%，零回归）** |
| 真实开源仓库 Review | `pluggy` / `packaging` / `click`（8 题，`deepseek-v4.1-flash`，含候选复核） | 完成复核 4/8 题：Precision **100.0%（3/3，0 误报）**、已打分 Recall **75.0%（3/4）**、F1 **85.7%**；另 4 题因思考输出截断未完成，端到端 Recall **37.5%（3/8）** |

## 安全模型与使用边界

- **应用层门控 vs 容器沙箱**：内置文件工具与 Git 查询强制执行路径越界、大小写不敏感受保护文件名（`.env*`、`.git`、`.ssh`、私钥等）与 `Policy` 鉴权（Hooks 无法绕过）；测试与命令子进程默认使用环境变量白名单。但在 `--sandbox local` 模式下，命令仍在宿主机进程执行，路径检查与 Git Worktree 不构成 OS 沙箱；面向不可信代码或需要硬隔离时，应启用 `--sandbox docker`（过滤敏感文件、`--env-file`、SQLite 会话库与符号链接后的隔离副本挂载、结束后校验指纹原子回写、断网 `--network none`、只读根文件系统、限制内存 / CPU / PID，超时通过 `docker rm -f` 回收进程树，并在恢复与分叉时沿用配置）。
- **验证与预算口径**：`verified` 仅代表工作区最后一次测试通过且文件内容未再变更，不能替代独立功能验收。Token 预算在请求前经 EMA 估算、响应后按 `usage` 校正，不是供应商侧硬计费限额；失败尝试仅在可能已产生输出（5xx / 超时 / 截断）时保守预留输出预算，429 限流或鉴权拒绝不虚扣输出预算但仍计入共享请求上限。
- **扩展与数据隐私**：Python 扩展以可信本地代码权限运行，只读探索子任务不会加载自定义扩展。SQLite 会话库保存完整模型输入与工具输出，请勿公开包含私有代码或凭据的本地数据库。

---

设计参考：[Pi](https://github.com/earendil-works/pi)、[Claude Code 公开文档](https://code.claude.com/docs/en/how-claude-code-works)、[DeepSeek Harness](https://github.com/deepseek-ai/deepseek-harness)、[oh-my-pi](https://github.com/can1357/oh-my-pi)。本项目由 Python 独立实现，未复制其运行时代码。
