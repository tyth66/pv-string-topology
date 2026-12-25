"""Parse a model reply without silently replacing earlier decisions."""
import json


class ReviewTruncated(ValueError):
    """Pi ended a read-only review before a complete answer was available."""


def _unique_object(pairs):
    obj = dict(pairs)
    if len(pairs) != len(obj):
        raise ValueError("Duplicate response key")
    return obj


def _reject_constant(value):
    raise ValueError(f"Non-finite number in model response: {value}")


def parse_review(text):
    stripped = text.strip()
    if stripped.startswith("```"):
        lines = stripped.splitlines()[1:]
        if lines and lines[-1].strip() == "```":
            lines.pop()
        stripped = "\n".join(lines)
    return json.loads(stripped, object_pairs_hook=_unique_object, parse_constant=_reject_constant)
