"""Keep agent-facing text compact and mechanically linked to the current code."""

import asyncio
from pathlib import Path
import re

import pytest


ROOT = Path(__file__).resolve().parents[1]
DOC_BUDGETS = {
    "AGENTS.md": 1024,
    "README.md": 4096,
    "SKILL.md": 512,
    "pv_agent/skills/pv-booklet/SKILL.md": 512,
}
DOCS_TOTAL_BUDGET = 0


def _agent_markdown_files() -> list[Path]:
    files = [ROOT / name for name in DOC_BUDGETS]
    return [path for path in files if path.is_file()]


def test_agent_documentation_stays_within_context_budget():
    sizes = {name: (ROOT / name).stat().st_size for name in DOC_BUDGETS}
    for name, limit in DOC_BUDGETS.items():
        assert sizes[name] <= limit, f"{name} is {sizes[name]} bytes; budget is {limit}"
    docs_total = sum(path.stat().st_size for path in (ROOT / "docs").rglob("*.md"))
    assert docs_total <= DOCS_TOTAL_BUDGET, f"docs Markdown total is {docs_total} bytes"


def test_agent_documentation_links_resolve():
    failures = []
    for source in _agent_markdown_files():
        text = source.read_text(encoding="utf-8")
        for target in re.findall(r"\[[^\]]*\]\(([^)]+)\)", text):
            if target.startswith(("http:", "https:", "mailto:", "#")):
                continue
            path = target.split("#", 1)[0]
            if not path:
                continue
            if not (source.parent / path).resolve().exists():
                failures.append(f"{source.relative_to(ROOT)} -> {target}")
    assert failures == []


def test_professional_mcp_surface_covers_gateway_lead_tools(tmp_path):
    pytest.importorskip("langchain_core")
    pytest.importorskip("jsonschema")
    pytest.importorskip("opentelemetry")
    pytest.importorskip("pydantic_settings")
    pytest.importorskip("mcp")
    from mcp.server.mcpserver import MCPServer

    from pv_agent.gateway import ROLE_TOOLS
    from pv_topology import tools
    from pv_topology.interfaces import operations
    from pv_topology.interfaces.mcp_server import mcp
    from pv_topology.interfaces.professional import register_tools

    base_names = {tool.name for tool in asyncio.run(mcp.list_tools())}
    server = MCPServer("contract-test")
    register_tools(server, tools.TaskStore(tmp_path), lambda function: function, operations._glyph_reply)
    professional_names = {tool.name for tool in asyncio.run(server.list_tools())}
    names = base_names | professional_names
    assert ROLE_TOOLS["lead"] <= names, sorted(ROLE_TOOLS["lead"] - names)
