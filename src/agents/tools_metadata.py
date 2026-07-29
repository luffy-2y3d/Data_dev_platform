"""Plane A metadata tools — read-only schema/catalog via the Dayu metadata MCP.

Data-isolation hard rule: these tools resolve table schemas and data-source metadata ONLY.
They must never return data rows. The MCP server itself exposes only metadata tools; we
additionally assert at load time that no data-fetch tool slipped into the set.
"""
from __future__ import annotations

import logging

from langchain_core.tools import BaseTool
from langchain_mcp_adapters.client import MultiServerMCPClient
from langchain_mcp_adapters.sessions import Connection, StreamableHttpConnection

from core import settings
from tagdev.errors import SafetyError

logger = logging.getLogger(__name__)

# Tool-name substrings that would indicate a data-leak path — must never be exposed.
FORBIDDEN_TOOL_PATTERNS = (
    "run_sql", "execute_sql", "exec_sql", "fetch", "query_data",
    "select_data", "raw_data", "dump",
)

_metadata_tools: list[BaseTool] = []
_mcp_client: MultiServerMCPClient | None = None


def _assert_no_data_tools(tools: list[BaseTool]) -> None:
    for t in tools:
        low = t.name.lower()
        for pat in FORBIDDEN_TOOL_PATTERNS:
            if pat in low:
                raise SafetyError(f"metadata MCP exposed a forbidden (data) tool: {t.name}")


async def load_metadata_tools() -> list[BaseTool]:
    """Connect to the metadata MCP and load its (schema-only) tools. Safe to call once."""
    global _metadata_tools, _mcp_client
    if _metadata_tools:
        return _metadata_tools
    if not settings.DAYU_META_URL:
        logger.warning("DAYU_META_URL not set — tag-dev agent will have no metadata tools")
        return _metadata_tools
    try:
        headers: dict[str, str] = {}
        if settings.DAYU_META_USERNAME:
            headers["X-Username"] = settings.DAYU_META_USERNAME
        if settings.DAYU_META_PASSWORD:
            headers["X-Password"] = settings.DAYU_META_PASSWORD.get_secret_value()
        connections: dict[str, Connection] = {
            "dayu_metadata": StreamableHttpConnection(
                transport="streamable_http",
                url=settings.DAYU_META_URL,
                headers=headers,
            )
        }
        _mcp_client = MultiServerMCPClient(connections)
        tools = await _mcp_client.get_tools()
        _assert_no_data_tools(tools)  # safety gate — refuses data tools at load time
        _metadata_tools = list(tools)
        logger.info("metadata MCP loaded %d tools: %s", len(tools), [t.name for t in tools])
    except Exception as e:
        logger.error("Failed to load metadata MCP tools: %s", e)
        _metadata_tools = []
        _mcp_client = None
    return _metadata_tools


def get_metadata_tools() -> list[BaseTool]:
    """Synchronous accessor — returns tools loaded by load_metadata_tools() (empty until loaded)."""
    return list(_metadata_tools)
