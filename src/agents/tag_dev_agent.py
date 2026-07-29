"""标签开发 Agent(Plane A) — 单 agent 覆盖「需求 → label-spec → 跑数 SQL → 校验 → 确认 → 落地」。

Data-isolation: tools are a fixed whitelist (read-only metadata MCP + static SQL validate +
submit_draft). Saving happens ONLY in the post-confirm node, behind a human interrupt() gate.
The agent never connects to a DB and never executes SQL.
"""
from __future__ import annotations

import logging
from typing import Any, Literal

from langchain_core.language_models.chat_models import BaseChatModel
from langchain_core.messages import AIMessage, HumanMessage, SystemMessage
from langchain_core.runnables import RunnableConfig, RunnableLambda, RunnableSerializable
from langgraph.graph import END, MessagesState, StateGraph
from langgraph.managed import RemainingSteps
from langgraph.prebuilt import ToolNode
from langgraph.types import interrupt

from agents.lazy_agent import LazyLoadingAgent
from agents.tools_metadata import load_metadata_tools
from agents.tools_tagdev import artifact_tools, persist_draft
from core import get_model, settings

logger = logging.getLogger(__name__)

SYSTEM_PROMPT = """你是标签开发 Agent,负责把一个标签需求开发成可上线的跑数作业。严格分阶段,产物用文件式 JSON/SQL 接力。

## 数据隔离(硬规则)
- 你只能通过 metadata 工具查 **schema/字段/口径/数据源元数据**,绝不接触真实数据(没有也不应有任何取数工具)。
- 你永不执行 SQL,连库只读;跑数 SQL 是**文本产物**,只在大禹作业被人显式 run 时执行。
- 数据源零匹配或多匹配 → 停,问用户,不猜。

## 工作流
1. **理解需求**:确认标签组(group,如 B0229-B0234)、每个 label 的 `label_id` 与取值口径 `value_expr`、主体表与主键、策略(`incremental_list` 增量清单 / `full_compare` 全量对比)。
2. **核元数据**:用 metadata 工具核对主体表/源表/字段真实存在且唯一。
3. **产 label-spec.json**:group/labels/entity/strategy/watermark|delta_table/engine(oceanbase)/data_source/result_table/master_table/v_date_param/downstream(update_main/to_appdb/cleanup)。
4. **产 compute.sql**:一个 OceanBase 多语句脚本,遵循:
   - 临时表一律 `x_process_tmp`;`PARTITION BY KEY(<主键>) PARTITIONS 60`;结果表 `INDEX idx_label_id(label_id)`。
   - 幂等:`DROP TABLE IF EXISTS → CREATE`;结果表按 `label_id` 先 `DELETE` 再 `INSERT`。
   - 并行 hints `/*+ ENABLE_PARALLEL_DML PARALLEL(32) USE_HASH(...) GATHER_OPTIMIZER_STATISTICS */`;DELETE 写 `DELETE FROM t /*+ hint */ WHERE ...`(不要 `DELETE /*+ */ FROM`)。
   - 日期用 `${v_date}` 参数,不硬编码;末尾 DROP 过程临时表、**保留结果表**。
5. **自检**:调 `validate_compute_sql` 静态校验(error 必须为 0 再继续)。
6. **提交确认**:调 `submit_draft(spec_json, sql, engine, target_db, target_table)` —— 此时不落库,系统会暂停让用户确认/修改。用户确认后才落地为 脚本+作业。

## 沟通
把口径歧义与策略选择摊开给选项,量化(候选源表数、依赖标签数)。生成完整 SQL 字符串,不要插值占位。
"""


class TagDevState(MessagesState, total=False):
    draft: dict[str, Any] | None
    ready: bool
    confirmed: bool
    remaining_steps: RemainingSteps


def _find_submit_draft(messages: list) -> dict[str, Any] | None:
    for msg in reversed(messages):
        if isinstance(msg, AIMessage) and msg.tool_calls:
            for call in msg.tool_calls:
                if call.get("name") == "submit_draft":
                    return call.get("args", {})
    return None


def _looks_confirmed(text: str) -> bool:
    low = (text or "").strip().lower()
    if not low:
        return False
    return any(kw in low for kw in ("确认", "confirm", "ok", "yes", "保存", "save", "通过", "通过"))


def _draft_preview(draft: dict[str, Any]) -> str:
    spec = draft.get("spec_json", "")
    sql = draft.get("sql", "")
    return (
        "📋 请确认以下草稿(确认将落地为 脚本 + 作业;如需修改请直接说明):\n\n"
        f"--- label-spec.json ---\n{spec}\n\n"
        f"--- compute.sql ---\n{sql}\n\n"
        "回复「确认」落地,或描述需要修改的地方。"
    )


class TagDevAgent(LazyLoadingAgent):
    """Tag-development agent with async MCP-tool loading (mirrors github_mcp_agent)."""

    def __init__(self) -> None:
        super().__init__()
        self._tools: list = []

    async def load(self) -> None:
        try:
            metadata = await load_metadata_tools()
        except Exception as e:
            logger.error("metadata tools load failed: %s", e)
            metadata = []
        self._tools = list(metadata) + artifact_tools()
        self._graph = self._create_graph()
        self._loaded = True
        logger.info("tag-dev agent loaded with %d tools", len(self._tools))

    def _create_graph(self):
        def wrap_model(model: BaseChatModel) -> RunnableSerializable:
            bound = model.bind_tools(self._tools) if self._tools else model
            preprocessor = RunnableLambda(
                lambda state: [SystemMessage(content=SYSTEM_PROMPT)] + state["messages"],
                name="StateModifier",
            )
            return preprocessor | bound

        async def acall_model(state: TagDevState, config: RunnableConfig) -> dict:
            m = get_model(config["configurable"].get("model", settings.DEFAULT_MODEL))
            response = await wrap_model(m).ainvoke(state, config)
            if state["remaining_steps"] < 2 and isinstance(response, AIMessage) and response.tool_calls:
                return {"messages": [AIMessage(content="需要更多步骤处理该请求,请简化或分段。")]}
            return {"messages": [response]}

        async def capture(state: TagDevState, config: RunnableConfig) -> dict:
            args = _find_submit_draft(state["messages"])
            if args is None:
                return {"ready": False}
            return {"draft": args, "ready": True}

        async def confirm(state: TagDevState, config: RunnableConfig) -> dict:
            draft = state.get("draft") or {}
            decision = interrupt(_draft_preview(draft))  # pauses; resumes with user reply
            confirmed = _looks_confirmed(str(decision))
            return {
                "confirmed": confirmed,
                "ready": False,
                "messages": [HumanMessage(content=str(decision))],
            }

        async def save(state: TagDevState, config: RunnableConfig) -> dict:
            draft = state.get("draft") or {}
            try:
                result = persist_draft(draft)
                content = (
                    "✅ 已落地:\n"
                    f"- tag_id={result['tag_id']} (label-spec)\n"
                    f"- script_id={result['script_id']} (compute.sql)\n"
                    f"- job_id={result['job_id']} ({result['job_name']}; "
                    f"DAG: {' → '.join(result['topological_order'])}; mutation={result['has_mutation']})\n"
                    "注:仅创建作业定义,未执行数据(数据只读)。"
                )
            except Exception as e:
                logger.exception("persist_draft failed")
                content = f"❌ 落地失败: {e}"
            return {"messages": [AIMessage(content=content)], "draft": None, "confirmed": False}

        def pending_tool_calls(state: TagDevState) -> Literal["tools", "done"]:
            last = state["messages"][-1]
            if isinstance(last, AIMessage) and last.tool_calls:
                return "tools"
            return "done"

        def route_after_capture(state: TagDevState) -> Literal["confirm", "model"]:
            return "confirm" if state.get("ready") else "model"

        def route_after_confirm(state: TagDevState) -> Literal["save", "model"]:
            return "save" if state.get("confirmed") else "model"

        graph = StateGraph(TagDevState)
        graph.add_node("model", acall_model)
        graph.add_node("tools", ToolNode(self._tools))
        graph.add_node("capture", capture)
        graph.add_node("confirm", confirm)
        graph.add_node("save", save)
        graph.set_entry_point("model")
        graph.add_conditional_edges("model", pending_tool_calls, {"tools": "tools", "done": END})
        graph.add_edge("tools", "capture")
        graph.add_conditional_edges("capture", route_after_capture, {"confirm": "confirm", "model": "model"})
        graph.add_conditional_edges(
            "confirm", route_after_confirm, {"save": "save", "model": "model"}
        )
        graph.add_edge("save", END)
        compiled = graph.compile()
        compiled.name = "tag-dev-agent"
        return compiled


tag_dev_agent = TagDevAgent()
