# 标签开发数据平台 — 架构设计（基于 agent-service-toolkit）

> 本文档是架构/设计文档，给出「建什么、复用什么、边界在哪、分几期」，供后续按阶段各自走「设计→计划→实现」循环。

## Context（为什么做这个）

要在 `agent-service-toolkit`（LangGraph v1 + FastAPI + Streamlit）脚手架上搭一个**标签开发平台**：用户提需求 → AI agent 生成标签加工 SQL → 人在回路确认/修改 → 落地为脚本/作业 → 最终由平台执行调度。

核心硬约束是 **LLM 层数据隔离 —— agent 可见元数据、绝不接触真实数据（防泄露）**。这条约束不是某个工具的实现细节，而是整个架构的分水岭，直接决定了下文的「双平面」结构。

## 已确认的需求与约束

- **交互**：混合模式 —— agent 生成 SQL + 实时预览，用户确认/修改后落地为脚本/作业（HITL）
- **执行**：平台自执行 + 自调度（目标态），但 **agent 层不连库**
- **Agent 信息边界**：**元数据可见（schema/字段/口径）、数据不可见（零泄露）**
- **目标数仓**：Greenplum + OceanBase（由现有 metadata MCP 印证）
- **首期切片**：端到端最薄 MVP

## 关键架构决策：双平面 + 一条数据隔离缝

平台切成两个被「数据隔离缝」严格分隔的平面。LLM 只活在平面 A，永远不过缝。

```
┌─────────── 平面 A：AI 编排面（数据隔离，LLM 在此）───────────┐
│  Streamlit 聊天 → 标签开发 Agent                              │
│   工具(只读元数据 + 产物管理):                                 │
│     · search_tables / get_table_schema / get_field_definition │
│       (metadata MCP 包装,只回 schema/注释/口径)                │
│     · save_script / create_job / assemble_job (产物管理)      │
│   HITL: interrupt() → 用户审/改 SQL → resume 落地             │
│   ✗ 无 run_sql、无任何 DB 连接、无原始数据回流                 │
└───────────────────────────┬───────────────────────────────────┘
                            │ 数据隔离缝
                            │ 下行只有「SQL 文本 + 元数据」
                            │ 上行只允许「白名单聚合/脱敏摘要」
┌─────────── 平面 B：执行/调度面（确定性代码，连库，LLM 不可见）───────────┐
│  执行引擎(连 GP/OB) · 校验(EXPLAIN/dry-run) · 调度(定时/依赖 DAG)         │
│  · 运行历史/日志                                                          │
│  结果默认只给人看(UI)；如需回灌 LLM,只回灌结构化/聚合/脱敏摘要            │
└──────────────────────────────────────────────────────────────────────────┘
```

**缝的规则（安全核心，贯穿所有阶段）：**
1. agent 工具集里**永远没有**直接连库/取数据的工具
2. 元数据工具只返回 schema/注释/口径，**不返回数据行**（MCP 调用严禁 `SELECT *`/数据查询）
3. 平面 B 的执行结果**默认不回灌 LLM**；如需回灌（如据报错让 agent 自修 SQL），只回灌「白名单聚合/脱敏摘要」（错误类型、影响行数、EXPLAIN 摘要）
4. 任何写操作（DDL/DML）必须 **HITL 确认后**才执行
5. DB 凭证只在平面 B，agent 进程不可达

## 领域模型（标签 / 脚本 / 作业）

> ⚠️ 以下定义是据「标签开发」通用语义的**推断**，审阅时请重点纠正。

- **标签 Tag**：实体的一个计算属性（如「企业是否高企」「客户近 30 天活跃度」）。字段：`tag_id`、名称、业务口径(自然语言)、数据类型、负责域/owner、来源表、状态(草稿/上线/下线)
- **脚本 Script**：计算一个标签（或一道工序）的 SQL。字段：`script_id`、名称、SQL 文本、目标库(GP/OB)、目标表、依赖的上游表/脚本、版本、状态、关联 tag
- **作业 Job**：可调度/可上线的运行单元，把一个或多个脚本组成 DAG/链 + 调度配置 + 参数。字段：`job_id`、名称、脚本 DAG、调度(cron/上游依赖)、参数、owner、运行历史

关系：`Tag ←1:N→ Script ←N:M→ Job`。

## 平面 A 设计（最大复用脚手架）

| 要建的 | 复用点（已具备） | 落点文件 |
|---|---|---|
| 标签开发 Agent | 新建 agent 文件 + `agents` dict 加一条 → 自动出现在 `/info`、`/{id}/stream`、UI 下拉 | `src/agents/<tag_dev_agent>.py` + `src/agents/agents.py` |
| Agent 工具 | `def fn` → `tool(fn)` → 加入 agent 的 `tools` → `bind_tools` + `ToolNode` | 新建 `src/agents/tools_metadata.py`（包 MCP）；扩展 `src/agents/tools.py`（产物工具） |
| HITL 确认 | LangGraph `interrupt()` + service 的 `Command(resume=)` 恢复路径（`_handle_input` 已检测 interrupt） | `src/service/service.py`（已具备，无需改） |
| 传标签/作业上下文 | `UserInput.agent_config` → `config["configurable"]` | `src/schema/schema.py`（已具备） |
| 草稿/迭代历史 | LangGraph checkpointer 按 `thread_id` 自动存，`/history` 可取 → 免新增「草稿」存储 | `src/memory/*`（已具备） |
| LLM 网关 | OpenAICompatible 已配（内部网关 / `gpt-5.4`） | `.env`（已具备） |
| 作业进度回流 UI | `TaskData`/`CustomData` + `bg_task_agent` 模板 + `st.status` 渲染 | `src/schema/task_data.py`、`src/agents/bg_task_agent/` |

**Agent 工具集（精确边界）：**
- 元数据类（只读 schema）：`search_tables(keyword)`、`get_table_schema(table)`、`get_field_definition(field)`、`search_tags(keyword)` —— 全走 metadata MCP，只回 schema
- 产物类：`save_script(name, sql, target_db, target_table, tag_id?)`、`create_job(name, script_ids[], schedule?, params)`、`assemble_job(...)`
- 校验类（平面 B 的薄壳，**无数据**）：`explain_sql(script_id)` —— 只回执行计划/语法校验摘要
- **❌ 明确不放**：`run_sql`、`fetch_data`、任何返回数据行的工具

**Agent 主流程**：理解需求 → 调元数据工具找表/字段 → 生成标签 SQL → `interrupt()` 暂停等用户确认 → 用户在 UI 改/确认 → `resume` → 调 `save_script`/`create_job` 落地。

## 平面 B 设计（新建，数据隔离）

- **执行引擎**：连 GP/OB 的连接池（GP/PG 走 psycopg；OB 走对应驱动），跑 SQL、抓影响行数/日志/超时/限流。纯确定性代码，LLM 不可见。
- **校验**：`EXPLAIN` / 语法预检 / dry-run（`LIMIT 0`），供平面 A 的 `explain_sql` 调用，**只回计划不回数据**。
- **调度**：首期手动触发；后续 APScheduler 或自建 worker + DB 队列做定时与依赖 DAG（重试、失败告警）。
- **运行历史**：每次执行落库（`job_id`、脚本、起止、状态、影响行数、错误摘要），UI 可查。
- **结果回灌策略**：默认结果只进 UI；要让 agent 据报错自修时，只回灌「白名单聚合摘要」。

## 持久化（新建业务库）

现状：只有 LangGraph 自身 checkpointer，**无业务持久化**。在 `src/service/service.py` 的 `lifespan`（唯一初始化口子，67–107 行）里增开业务 DB 上下文，挂到 `app.state` 或注入 `config["configurable"]`。复用 `DATABASE_TYPE`（sqlite/postgres）设置。

业务表：`tag` / `script` / `script_version` / `job` / `job_script` / `job_run`。建议新建 `src/repository/`（与 `src/memory/` 同级）放领域持久化，与 LangGraph 的 checkpoint 存储分开。

## 前端（复用 + 新增页）

现状：单文件单屏聊天（`src/streamlit_app.py`，599 行，无多页）。改造：
- `main()` body 包 `st.tabs(["标签开发(聊天)","脚本","作业","运行历史"])` 或上 `st.navigation` 多页
- **聊天页**：复用现有 chat + tool-call 渲染 + `st.status`/`TaskData` 进度
- **脚本页**：SQL 预览/编辑（`st.text_area` 起步，后续上 code editor）+ 版本 + 状态 + 「试跑校验(EXPLAIN)」按钮（调平面 B 校验，结果**不回灌 agent**）
- **作业页**：脚本 DAG 组装 + 调度配置 + 手动触发
- **运行历史页**：`job_run` 列表 + 日志
- agent 下拉自动出现新 agent（`agents.py` dict 驱动，零额外接线）

## 端到端最薄 MVP（首期落地范围）

全链路每层最薄一层，跑通「需求 → SQL → 确认 → 脚本 → 作业 → 校验」：
1. **平面 A**：1 个标签开发 agent + 元数据工具(`search_tables`/`get_table_schema`) + 产物工具(`save_script`/`create_job`) + HITL `interrupt`
2. **领域持久化**：`tag`/`script`/`job` 最小三张表（sqlite 即可）
3. **平面 B**：仅「EXPLAIN/语法校验」薄壳（无数据回流），证明脚本可执行
4. **前端**：聊天 + 脚本预览/确认 + 作业列表

**MVP 明确不含**：真实数据执行、调度器、多用户/RBAC（留后续阶段）。

## 分阶段路线图

- **Phase 1 — MVP**：AI 编排 + 元数据 + HITL + 脚本/作业产物 + 无数据校验
- **Phase 2 — 执行**：平面 B 执行引擎，真实跑 SQL（写表）、运行历史、手动触发作业
- **Phase 3 — 调度**：定时 + 依赖 DAG 调度，重试/告警
- **Phase 4 — 生产加固**：多用户/RBAC、DB 凭证密管、可观测、资源限流、结果回灌白名单

每个阶段各自走「设计→计划→实现」循环，不在本期一次铺开。

## 安全清单（贯穿所有阶段，实现时逐条勾掉）

- [ ] agent 工具集白名单：永不出现取数据工具（代码评审 + 测试断言）
- [ ] metadata MCP 调用只取 schema，禁 `SELECT *`/数据查询
- [ ] 平面 B 结果默认不回灌 LLM；回灌须过聚合/脱敏白名单
- [ ] 写操作（DDL/DML）必须 HITL 确认后才执行
- [ ] DB 凭证只在平面 B，agent 进程不可达

## 验证（设计如何被检验）

- **链路走查**：拿 2–3 个真实标签需求，纸面走一遍「需求→SQL→确认→脚本→作业→EXPLAIN」，确认工具集够用、HITL 卡点正确、数据隔离缝无漏洞
- **安全走查**：逐条对「数据不泄露」—— 模拟 agent 试图取数据（应无工具可用）；模拟执行结果回流（应被白名单拦）
- **后续实现时的端到端验证**：`streamlit run src/streamlit_app.py` + `python src/run_service.py`，跑通一个标签从需求到作业的全流程；单测覆盖 agent 工具边界（断言工具集不含数据工具）、HITL 流程、平面 B 校验返回不含数据行
