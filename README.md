# 🏷️ data_dev_platform — 标签开发数据平台

在 [agent-service-toolkit](https://github.com/JoshuaC215/agent-service-toolkit)(LangGraph v1 + FastAPI + Streamlit)脚手架上搭建的**标签开发平台**:用户提需求 → AI agent 生成标签加工 SQL → 人在回路确认/修改 → 落地为脚本/作业。

> 本项目为二次开发,复用了 agent-service-toolkit(MIT License,Copyright (c) 2024 Joshua Carroll),原 `LICENSE` 已保留。

## 核心硬约束:LLM 层数据隔离

agent 可见元数据、**绝不接触真实数据(防泄露)**。这条约束是架构分水岭:

- agent 工具集里**永远没有**连库/取数工具(白名单,加载时还断言"无数据工具")
- 元数据工具只回 **schema/字段/口径**,不回数据行
- 任何写操作(落地脚本/作业)必须 **HITL 人工确认**(`interrupt()` 暂停 → 用户改/确认 → resume 才执行)
- DB / 平台凭证只放 `.env`,agent 进程不可达

## 双平面架构

```
┌─────────── 平面 A:AI 编排面(数据隔离,LLM 在此)───────────┐
│  Streamlit 聊天 → 标签开发 Agent(tag-dev-agent)             │
│   工具(只读元数据 + 产物管理 + 静态校验):                   │
│     · 元数据 MCP(search_tables / get_table_schema / ...)   │
│     · submit_draft / validate_compute_sql                  │
│   HITL: interrupt() → 用户审/改 SQL → resume 落地           │
│   ✗ 无 run_sql、无 DB 连接、无原始数据回流                  │
└───────────────────────────┬───────────────────────────────┘
                            │ 数据隔离缝
┌─────────── 平面 B:执行/调度面(确定性代码,LLM 不可见)──────┐
│  静态校验(sqlglot 分类 + 11 条生产规则) · 产物持久化          │
│  (Phase 2)真实执行/调度 → 经大禹平台 API(执行由大禹负责)     │
└──────────────────────────────────────────────────────────┘
```

## 主要功能(MVP)

- **标签开发 Agent**(`tag-dev-agent`,默认):需求 → 查元数据 → 生成 `label-spec.json` + 跑数 SQL → 静态自检 → 人工确认 → 落地为 脚本/作业
- **领域核心**(`src/tagdev/`):`label-spec` 校验、4 节点 `dayu-job/v1` manifest 组装、sqlglot SQL 分类、11 条生产规则静态审查(移植自领域先行实践)
- **持久化**(`src/repository/`):sqlite 存 `tag` / `script` / `job`(与 LangGraph checkpoint 分开)
- **前端**:聊天页 + 产物浏览(标签组 / 脚本 / 作业)+ 静态校验按钮
- **API**:`/tagdev/{tags,scripts,scripts/{id},jobs}` 列表 + `/tagdev/validate-sql`

## 运行

依赖 `uv` 与 Python 3.12。

```bash
# 1. 配置 .env(参考下方变量;LLM 网关、元数据 MCP、大禹平台凭证)
cp .env.example .env   # 再按实际填写

# 2. 启动 API(默认 :8080)
uv run python src/run_service.py

# 3. 启动 UI(默认 :8501)
uv run streamlit run src/streamlit_app.py

# 4. 测试(平台自有用例)
uv run pytest tests/test_tagdev_manifest.py tests/test_tagdev_label.py \
              tests/test_tagdev_sql_review.py tests/test_repository.py \
              tests/test_tagdev_tools.py
```

## 关键环境变量(`.env`,勿提交)

| 变量 | 说明 |
|---|---|
| `COMPATIBLE_MODEL` / `COMPATIBLE_API_KEY` / `COMPATIBLE_BASE_URL` | LLM 网关(OpenAI 兼容) |
| `AUTH_SECRET` | API bearer 鉴权(生产必设) |
| `DATABASE_TYPE` / `SQLITE_DB_PATH` | LangGraph checkpoint 存储 |
| `DAYU_META_URL` / `DAYU_META_USERNAME` / `DAYU_META_PASSWORD` | 平面 A 元数据 MCP(只读 schema) |
| `DAYU_BASE_URL` / `DAYU_JOB_USERNAME` / `DAYU_JOB_PASSWORD` / `DAYU_PROJECT_CODE` | 平面 B 大禹平台(Phase 2 执行用) |
| `TAGDEV_DB_PATH` | 业务库(tag/script/job,默认 `data/tagdev.db`) |

## 代码结构

```
src/
  agents/            # tag_dev_agent.py + tools_metadata.py + tools_tagdev.py + agents.py
  tagdev/            # 领域核心:errors / manifest(classify_sql) / label(validate+build) / sql_review
  repository/        # sqlite 业务持久化(tag/script/job)
  service/service.py # FastAPI + /tagdev/* 端点 + lifespan 初始化
  streamlit_app.py   # UI:聊天页 + 产物浏览
tests/               # test_tagdev_* + test_repository(平台自有用例)
```

## 安全清单(数据隔离,贯穿实现)

- [x] agent 工具白名单:永不出现取数据工具(测试断言)
- [x] metadata MCP 只取 schema,禁数据查询
- [x] 平面 B 校验结果默认不回灌 LLM
- [x] 写操作必须 HITL 确认后才执行
- [x] DB / 平台凭证只在 `.env`,agent 进程不可达

## 路线图

- **Phase 1 — MVP(已完成)**:AI 编排 + 元数据 + HITL + 脚本/作业产物 + 无数据校验
- **Phase 2 — 执行**:经大禹平台 API 真实跑 SQL、运行历史、手动触发作业
- **Phase 3 — 调度**:定时 + 依赖 DAG、重试/告警
- **Phase 4 — 生产加固**:多用户/RBAC、凭证密管、可观测、资源限流
