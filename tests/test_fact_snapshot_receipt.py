"""Projection must reject receipts that do not describe the facts being compiled."""

import pytest

from pv_topology.contracts.fact_snapshot import FACT_RULES, compile_facts
from pv_topology.contracts.facts import facts_digest


def test_compile_facts_rejects_receipt_mismatch():
    doc = {"inventory_id": "inventory-1"}
    receipt = {
        "inventory_id": "inventory-1",
        "rules": FACT_RULES,
        "facts_digest": facts_digest(doc),
        "review": {},
    }
    with pytest.raises(TypeError, match="receipt"):
        compile_facts({"job_id": "job"}, {}, doc, [])
    with pytest.raises(ValueError, match="RECEIPT_INVENTORY_MISMATCH"):
        compile_facts({"job_id": "job"}, {}, doc, {**receipt, "inventory_id": "other"})
    with pytest.raises(ValueError, match="RECEIPT_RULES_MISMATCH"):
        compile_facts({"job_id": "job"}, {}, doc, {**receipt, "rules": "drawing-facts/old"})
    with pytest.raises(ValueError, match="RECEIPT_FACTS_DIGEST_MISMATCH"):
        compile_facts({"job_id": "job"}, {}, doc, {**receipt, "facts_digest": "0" * 64})
