"""Keep agent-facing skill docs aligned with executable tool contracts."""

import asyncio
from pathlib import Path
import re

import pytest
pytest.importorskip("langchain_core")
pytest.importorskip("jsonschema")
pytest.importorskip("opentelemetry")
pytest.importorskip("pydantic_settings")

from pv_agent.gateway import AGENT_TOOLS, ARTIFACTS, ROLE_TOOLS


ROOT = Path(__file__).resolve().parents[1]


def test_skill_documents_all_agent_tools_and_artifact_roles():
    skill = (ROOT / "SKILL.md").read_text(encoding="utf-8")
    missing_tools = sorted(tool for tool in AGENT_TOOLS if not re.search(rf"\b{re.escape(tool)}\b", skill))
    assert missing_tools == [], f"SKILL.md is missing agent tools: {missing_tools}"
    role_line = next(line for line in skill.splitlines() if "role 取" in line)
    missing_artifacts = sorted(
        role for role in ARTIFACTS if not re.search(rf"\b{re.escape(role)}\b", role_line)
    )
    assert missing_artifacts == [], f"SKILL.md read_artifact roles are missing: {missing_artifacts}"


def test_pv_booklet_skill_and_client_prompt_keep_delivery_controls():
    booklet = (ROOT / "pv_agent" / "skills" / "pv-booklet" / "SKILL.md").read_text(encoding="utf-8")
    for token in ("confirm_booklet", "request_delivery", "record_string_count", "independent_review",
                  "review_evidence", "select_candidate", "commit_candidate"):
        assert token in booklet, f"pv-booklet skill is missing {token}"
    client_prompt = (ROOT / "agents" / "openai.yaml").read_text(encoding="utf-8")
    for token in ("review_evidence", "independent_review", "confirm_booklet", "request_delivery"):
        assert token in client_prompt, f"agents/openai.yaml is missing {token}"


def test_professional_mcp_surface_covers_gateway_lead_tools(tmp_path):
    pytest.importorskip("mcp")
    from mcp.server.mcpserver import MCPServer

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
