"""Versioned contract for recoverable station orchestration state."""

from __future__ import annotations

from collections.abc import Mapping
from copy import deepcopy


STATION_PHASES = frozenset({
    "created",
    "booklet_processing",
    "booklet_barrier",
    "candidate_generation",
    "station_review",
    "compiling",
    "validating",
    "ready_to_publish",
    "published",
    "failed",
    "cancelled",
})
BOOKLET_PHASES = frozenset({"pending", "running", "completed", "failed", "cancelled"})
STATION_REVIEW_PHASES = STATION_PHASES | {"pending", "completed"}
STATE_FIELDS = frozenset({"schema_version", "revision", "phase", "booklets", "station_review"})
PUBLISH_PROOF_FIELDS = frozenset({
    "topology_digest",
    "confirmation_topology_digest",
    "confirmation_digest",
    "version",
})


def _text(value, label):
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{label} must be non-empty text")
    return value.strip()


def _nonnegative_integer(value, label):
    if type(value) is not int or value < 0:
        raise ValueError(f"{label} must be a nonnegative integer")
    return value


def new_station_review_state(booklet_ids):
    booklet_ids = [_text(booklet_id, "booklet_id") for booklet_id in booklet_ids]
    if len(set(booklet_ids)) != len(booklet_ids) or not booklet_ids:
        raise ValueError("station review state requires unique booklet ids")
    return {
        "schema_version": 1,
        "revision": 0,
        "phase": "created",
        "booklets": {
            booklet_id: {"phase": "pending", "revision": 0}
            for booklet_id in booklet_ids
        },
        "station_review": {"phase": "pending", "revision": 0},
    }


def validate_station_review_state(document, *, booklet_ids=None):
    if not isinstance(document, Mapping) or set(document) != STATE_FIELDS:
        raise ValueError("station review state has an invalid shape")
    if document["schema_version"] != 1:
        raise ValueError("unsupported station review state schema")
    revision = _nonnegative_integer(document["revision"], "station review state revision")
    phase = _text(document["phase"], "station review state phase")
    if phase not in STATION_PHASES:
        raise ValueError("station review state has an invalid phase")
    rows = document["booklets"]
    if not isinstance(rows, Mapping) or not rows:
        raise ValueError("station review state must contain booklets")
    if booklet_ids is not None and set(rows) != set(booklet_ids):
        raise ValueError("station review state booklet ids do not match the station job")
    normalized_booklets = {}
    for booklet_id, row in rows.items():
        booklet_id = _text(booklet_id, "station review booklet id")
        if not isinstance(row, Mapping) or set(row) < {"phase", "revision"}:
            raise ValueError(f"station review booklet {booklet_id} has an invalid shape")
        booklet_phase = _text(row["phase"], f"station review booklet {booklet_id} phase")
        if booklet_phase not in BOOKLET_PHASES:
            raise ValueError(f"station review booklet {booklet_id} has an invalid phase")
        normalized_booklets[booklet_id] = {
            **deepcopy(dict(row)),
            "phase": booklet_phase,
            "revision": _nonnegative_integer(row["revision"], f"station review booklet {booklet_id} revision"),
        }
    station_review = document["station_review"]
    if not isinstance(station_review, Mapping) or set(station_review) < {"phase", "revision"}:
        raise ValueError("station review state station_review has an invalid shape")
    review_phase = _text(station_review["phase"], "station review state station_review phase")
    if review_phase not in STATION_REVIEW_PHASES:
        raise ValueError("station review state station_review has an invalid phase")
    normalized_review = {
        **deepcopy(dict(station_review)),
        "phase": review_phase,
        "revision": _nonnegative_integer(station_review["revision"], "station review state station_review revision"),
    }
    if phase in {"ready_to_publish", "published"}:
        missing = sorted(PUBLISH_PROOF_FIELDS - normalized_review.keys())
        if missing:
            raise ValueError(f"station review publish proof is missing: {missing}")
        for field in PUBLISH_PROOF_FIELDS:
            _text(normalized_review[field], f"station review publish proof {field}")
    return {
        "schema_version": 1,
        "revision": revision,
        "phase": phase,
        "booklets": normalized_booklets,
        "station_review": normalized_review,
    }


def advance_station_review_state(document, *, phase, booklet_id=None, detail=None):
    state = validate_station_review_state(document)
    phase = _text(phase, "station review phase")
    if phase not in STATION_PHASES and phase not in BOOKLET_PHASES:
        raise ValueError("station review transition has an invalid phase")
    if state["phase"] == "published":
        if booklet_id is not None or phase != "published":
            raise ValueError("published station state cannot be overwritten")
        if detail is not None and detail.get("version") != state["station_review"]["version"]:
            raise ValueError("published station state version cannot be replaced")
    result = deepcopy(state)
    result["revision"] += 1
    if booklet_id is None:
        if phase not in STATION_PHASES:
            raise ValueError("station transition requires a station phase")
        result["phase"] = phase
        result["station_review"] = {
            **result["station_review"],
            "phase": "completed" if phase in {"ready_to_publish", "published"} else phase,
            "revision": result["revision"],
        }
    else:
        booklet_id = _text(booklet_id, "station review booklet_id")
        if booklet_id not in result["booklets"]:
            raise ValueError(f"unknown station review booklet: {booklet_id}")
        if phase not in BOOKLET_PHASES:
            raise ValueError("booklet transition requires a booklet phase")
        result["booklets"][booklet_id] = {
            **result["booklets"][booklet_id],
            "phase": phase,
            "revision": result["revision"],
        }
    if detail is not None:
        if not isinstance(detail, Mapping):
            raise TypeError("station review transition detail must be a mapping")
        target = result["booklets"][booklet_id] if booklet_id is not None else result["station_review"]
        target.update(deepcopy(dict(detail)))
    return validate_station_review_state(result)
