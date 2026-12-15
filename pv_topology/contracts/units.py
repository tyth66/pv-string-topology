"""Unit-level role and decision values shared by workflow, MCP, and automation."""

from __future__ import annotations

UNIT_ROLES = ("wiring", "access", "system", "drawing", "notes")
EXTRACTION_ROLES = ("wiring", "access")
UNIT_DECISIONS = ("extract", "reference", "ignore")
