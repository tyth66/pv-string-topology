"""Persist evidence-backed whole-booklet string count expectations."""

from pv_topology.contracts.artifacts import fingerprint
from pv_topology.workflow.evidence import _nonoverlay_view_matches, _reference_unit
from pv_topology.workspace.io import read_json, write_json_atomic


SCHEMA_VERSION = 1
RECORD_NAME = "string_count.json"
REVIEW_NAME = "independent_review.json"
REVIEW_SCHEMA_VERSION = 1
DOCUMENT_FIELDS = frozenset({"schema_version", "revisions", "digest"})
REVISION_FIELDS = frozenset({
    "revision",
    "count",
    "previous_count",
    "external_expected",
    "unit_id",
    "source_ref",
    "basis",
    "difference_basis",
    "independent_review",
})
REVIEW_DOCUMENT_FIELDS = frozenset({"schema_version", "views", "observations"})
REVIEW_VIEW_FIELDS = frozenset({
    "role",
    "unit_id",
    "source_ref",
    "full",
    "overlay",
    "review_session",
})
OBSERVATION_FIELDS = frozenset({
    "observation_id",
    "count",
    "unit_ids",
    "views",
    "basis",
    "reviewer",
    "review_session",
    "digest",
})
REVIEWER = "independent_review"


def _valid_expected(value):
    return value is None or (isinstance(value, int) and not isinstance(value, bool) and value >= 0)


def _nonempty_text(value):
    return isinstance(value, str) and bool(value.strip())


def record_path(store, task_id):
    return store.task_directory(task_id) / RECORD_NAME


def review_path(store, task_id):
    return store.task_directory(task_id) / REVIEW_NAME


def _digest(revisions):
    return fingerprint({"schema_version": SCHEMA_VERSION, "revisions": revisions})


def _observation_digest(observation):
    payload = {key: observation[key] for key in OBSERVATION_FIELDS if key != "digest"}
    return fingerprint(payload)


def _ledger_units(ledger):
    return {unit.get("unit_id") for unit in ledger.get("units") or [] if isinstance(unit, dict)}


def _check_review_view(ledger, view, *, require_full):
    if not isinstance(view, dict) or set(view) != REVIEW_VIEW_FIELDS:
        raise ValueError("independent review view has an invalid shape")
    if view.get("role") != "reviewer":
        raise ValueError("independent review evidence must come from the reviewer")
    unit_id = view.get("unit_id")
    source_ref = view.get("source_ref")
    if not isinstance(unit_id, str) or unit_id not in _ledger_units(ledger):
        raise ValueError("independent review view must identify a booklet unit")
    if not _nonempty_text(view.get("review_session")):
        raise ValueError("independent review view needs a review_session")
    if not isinstance(source_ref, dict) or source_ref.get("unit_id") != unit_id:
        raise ValueError("independent review source_ref must match its unit")
    if not isinstance(view.get("full"), bool) or not isinstance(view.get("overlay"), bool):
        raise ValueError("independent review view flags must be booleans")
    if view.get("overlay") is not False:
        raise ValueError("independent review evidence must be non-overlay")
    if require_full and view.get("full") is not True:
        raise ValueError("independent review evidence must be a full non-overlay view")
    if not any(
        isinstance(recorded, dict)
        and recorded.get("unit_id") == unit_id
        and recorded.get("full") is view.get("full")
        and recorded.get("overlay") is False
        and recorded.get("source_ref") == source_ref
        for recorded in ledger.get("views") or []
    ):
        raise ValueError("independent review view does not match a recorded original view")
    if not _nonoverlay_view_matches(ledger, source_ref):
        raise ValueError("independent review source_ref is not a non-overlay original view")


def _load_review_document(store, task_id):
    path = review_path(store, task_id)
    if not path.is_file():
        return {"schema_version": REVIEW_SCHEMA_VERSION, "views": [], "observations": []}
    document = read_json(path)
    if (
        not isinstance(document, dict)
        or set(document) != REVIEW_DOCUMENT_FIELDS
        or document.get("schema_version") != REVIEW_SCHEMA_VERSION
        or not isinstance(document.get("views"), list)
        or not isinstance(document.get("observations"), list)
    ):
        raise ValueError("independent review document has an invalid shape")
    return document


def _validate_observation(ledger, observation, *, store=None, task_id=None):
    if not isinstance(observation, dict) or set(observation) != OBSERVATION_FIELDS:
        raise ValueError("independent review observation has an invalid shape")
    observation_id = observation.get("observation_id")
    if not _nonempty_text(observation_id):
        raise ValueError("independent review observation needs an observation_id")
    if observation.get("reviewer") != REVIEWER:
        raise ValueError("independent observation must come from independent_review")
    if not _nonempty_text(observation.get("review_session")):
        raise ValueError("independent review observation needs a review_session")
    count = observation.get("count")
    if not _valid_expected(count) or count is None:
        raise ValueError("independent review observation has an invalid count")
    if not _nonempty_text(observation.get("basis")):
        raise ValueError("independent review observation needs a non-empty basis")
    if observation.get("digest") != _observation_digest(observation):
        raise ValueError("independent review observation digest mismatch")
    units = _ledger_units(ledger)
    unit_ids = observation.get("unit_ids")
    if (
        not isinstance(unit_ids, list)
        or not unit_ids
        or len(set(unit_ids)) != len(unit_ids)
        or any(not isinstance(unit_id, str) or unit_id not in units for unit_id in unit_ids)
    ):
        raise ValueError("independent review observation has invalid unit_ids")
    views = observation.get("views")
    if not isinstance(views, list) or not views:
        raise ValueError("independent review observation needs full non-overlay views")
    covered = set()
    for view in views:
        _check_review_view(ledger, view, require_full=True)
        if view["unit_id"] not in unit_ids:
            raise ValueError("independent review view is outside its observation units")
        if view["review_session"] != observation["review_session"]:
            raise ValueError("independent review views must come from the same review session")
        covered.add(view["unit_id"])
    if covered != set(unit_ids):
        raise ValueError("independent review observation is missing full views for its units")
    if store is not None and task_id is not None:
        document = _load_review_document(store, task_id)
        matches = [item for item in document["observations"]
                   if isinstance(item, dict) and item.get("observation_id") == observation_id]
        if len(matches) != 1 or matches[0] != observation:
            raise ValueError("independent review observation does not match saved reviewer evidence")
        if any(view not in document["views"] for view in views):
            raise ValueError("independent review view was not recorded by the reviewer")
    return observation


def record_reviewer_views(store, task_id, views):
    """Persist original views actually returned to the isolated reviewer role."""
    if not isinstance(views, list) or not views:
        raise ValueError("reviewer views must be a non-empty list")
    with store.lock(task_id):
        ledger = store.read_artifact(task_id, "units")
        document = _load_review_document(store, task_id)
        for view in views:
            _check_review_view(ledger, view, require_full=False)
            if view not in document["views"]:
                document["views"].append(view)
        write_json_atomic(review_path(store, task_id), document)


def record_independent_observation(store, task_id, *, unit_ids, count, basis, review_session):
    """Record an independent reviewer's count observation from its full original views."""
    if not isinstance(unit_ids, list) or not unit_ids or len(set(unit_ids)) != len(unit_ids):
        raise ValueError("unit_ids must be a non-empty list without duplicates")
    if not _valid_expected(count) or count is None:
        raise ValueError("independent review count must be a nonnegative integer")
    if not _nonempty_text(basis):
        raise ValueError("independent review basis must be non-empty")
    if not _nonempty_text(review_session):
        raise ValueError("review_session must be a non-empty string")
    with store.lock(task_id):
        ledger = store.read_artifact(task_id, "units")
        units = _ledger_units(ledger)
        if any(not isinstance(unit_id, str) or unit_id not in units for unit_id in unit_ids):
            raise ValueError("independent review unit_ids must identify this booklet's units")
        document = _load_review_document(store, task_id)
        evidence = []
        for unit_id in unit_ids:
            matches = [
                view for view in document["views"]
                if isinstance(view, dict)
                and view.get("role") == "reviewer"
                and view.get("unit_id") == unit_id
                and view.get("full") is True
                and view.get("overlay") is False
                and view.get("review_session") == review_session
            ]
            if not matches:
                raise ValueError(
                    f"independent reviewer has no full non-overlay view for unit {unit_id} in this review"
                )
            for view in matches:
                _check_review_view(ledger, view, require_full=True)
                if view not in evidence:
                    evidence.append(view)
        number = len(document["observations"]) + 1
        existing_ids = {
            item.get("observation_id") for item in document["observations"] if isinstance(item, dict)
        }
        while f"review-{number}" in existing_ids:
            number += 1
        payload = {
            "observation_id": f"review-{number}",
            "count": count,
            "unit_ids": list(unit_ids),
            "views": evidence,
            "basis": basis,
            "reviewer": REVIEWER,
            "review_session": review_session,
        }
        observation = {**payload, "digest": fingerprint(payload)}
        _validate_observation(ledger, observation)
        document["observations"].append(observation)
        write_json_atomic(review_path(store, task_id), document)
        return observation


def _check_source_ref(ledger, unit_id, source_ref):
    units = {unit.get("unit_id") for unit in ledger.get("units") or [] if isinstance(unit, dict)}
    if not isinstance(unit_id, str) or unit_id not in units:
        raise ValueError("unit_id must identify a unit in this booklet")
    if not isinstance(source_ref, dict) or source_ref.get("unit_id") != unit_id:
        raise ValueError("source_ref.unit_id must match unit_id")
    if not _nonoverlay_view_matches(ledger, source_ref) or _reference_unit(ledger, source_ref) != unit_id:
        raise ValueError("source_ref must match a viewed non-overlay source_ref for this unit (view_unit at scale >= 1)")
    if not any(isinstance(view, dict) and view.get("unit_id") == unit_id
               and view.get("overlay") is False and not view.get("overview") and view.get("source_ref") == source_ref
               for view in ledger.get("views") or []):
        raise ValueError("source_ref must exactly match a recorded view_unit result for this unit")


def validate_record(ledger, record, external_expected, *, store=None, task_id=None):
    """Validate a saved record and return its current expected string count."""
    if not _valid_expected(external_expected):
        raise ValueError("external expected must be a nonnegative integer or null")
    if not isinstance(record, dict) or set(record) != DOCUMENT_FIELDS:
        raise ValueError("string count record has an invalid document shape")
    if record.get("schema_version") != SCHEMA_VERSION:
        raise ValueError("string count record schema_version is not supported")
    revisions = record.get("revisions")
    if not isinstance(revisions, list) or not revisions:
        raise ValueError("string count record must contain at least one revision")
    if record.get("digest") != _digest(revisions):
        raise ValueError("string count record digest mismatch")

    previous = external_expected
    for expected_revision, revision in enumerate(revisions, 1):
        allowed_fields = (REVISION_FIELDS, REVISION_FIELDS - {"independent_review"})
        if not isinstance(revision, dict) or set(revision) not in allowed_fields:
            raise ValueError(f"string count revision {expected_revision} has an invalid shape")
        if revision.get("revision") != expected_revision:
            raise ValueError(f"string count revision numbering is invalid at {expected_revision}")
        if revision.get("external_expected") != external_expected:
            raise ValueError("string count record belongs to a different external expected value")
        count = revision.get("count")
        if not _valid_expected(count) or count is None:
            raise ValueError(f"string count revision {expected_revision} has an invalid count")
        if revision.get("previous_count") != previous:
            raise ValueError(f"string count revision {expected_revision} has an invalid previous_count")
        if not _nonempty_text(revision.get("basis")):
            raise ValueError(f"string count revision {expected_revision} needs a non-empty basis")
        difference_basis = revision.get("difference_basis")
        if difference_basis is not None and not _nonempty_text(difference_basis):
            raise ValueError(f"string count revision {expected_revision} has an invalid difference_basis")
        if previous is not None and count != previous and not _nonempty_text(difference_basis):
            raise ValueError(f"string count revision {expected_revision} needs difference_basis when changing the expected count")
        independent_review = revision.get("independent_review")
        if previous is not None and count != previous and independent_review is None:
            raise ValueError(
                f"string count revision {expected_revision} needs independent_review when changing an existing expected count"
            )
        if independent_review is not None:
            _validate_observation(ledger, independent_review, store=store, task_id=task_id)
            if independent_review["count"] != count:
                raise ValueError(
                    f"string count revision {expected_revision} independent review count does not match the recorded count"
                )
        _check_source_ref(ledger, revision.get("unit_id"), revision.get("source_ref"))
        previous = count
    return previous


def load_record(store, task_id):
    path = record_path(store, task_id)
    if not path.is_file():
        return None
    return read_json(path)


def selection_digest(store, task_id):
    path = record_path(store, task_id)
    if not path.is_file():
        return None
    record = read_json(path)
    digest = record.get("digest") if isinstance(record, dict) else None
    return digest if isinstance(digest, str) and digest else fingerprint(record)


def _saved_observation(store, task_id, ledger, observation_id):
    document = _load_review_document(store, task_id)
    matches = [item for item in document["observations"]
               if isinstance(item, dict) and item.get("observation_id") == observation_id]
    if len(matches) != 1:
        raise ValueError("independent_review_id does not identify a saved independent observation")
    return _validate_observation(ledger, matches[0], store=store, task_id=task_id)


def fact_count_evidence(store, task_id, context, expected, observation_id):
    """Bind independent counts to the same original drawings."""
    with store.lock(task_id):
        sources = store.read_task(task_id)["sources"]
        if {key: item["sha256"] for key, item in sources.items()} != context.hashes:
            raise ValueError("Sources differ from the reviewed task")
        record = load_record(store, task_id)
        if record is None and observation_id is None:
            return expected, None, None
        ledger = store.read_artifact(task_id, "units")
        if record is not None:
            expected = validate_record(ledger, record, expected, store=store, task_id=task_id)
        if observation_id is None:
            return expected, None, record
        observation = _saved_observation(store, task_id, ledger, observation_id)
        return expected, observation, record


def record_count(store, task_id, *, count, unit_id, source_ref, basis, difference_basis=None,
                 external_expected=None, independent_review_id=None):
    """Append an evidence-backed whole-booklet count proposal or revision."""
    if not _valid_expected(count) or count is None:
        raise ValueError("count must be a nonnegative integer")
    if not _valid_expected(external_expected):
        raise ValueError("external expected must be a nonnegative integer or null")
    if not _nonempty_text(basis):
        raise ValueError("basis must explain the visible whole-booklet drawing evidence")
    if difference_basis is not None and not _nonempty_text(difference_basis):
        raise ValueError("difference_basis must be non-empty when provided")
    if independent_review_id is not None and not _nonempty_text(independent_review_id):
        raise ValueError("independent_review_id must be a non-empty string")

    with store.lock(task_id):
        ledger = store.read_artifact(task_id, "units")
        existing = load_record(store, task_id)
        revisions = []
        if existing is not None:
            validate_record(ledger, existing, external_expected, store=store, task_id=task_id)
            revisions = list(existing["revisions"])
        previous = revisions[-1]["count"] if revisions else external_expected
        if previous is not None and count != previous and not _nonempty_text(difference_basis):
            raise ValueError("difference_basis is required when changing the external or recorded expected count")
        changing_existing = previous is not None and count != previous
        if changing_existing and independent_review_id is None:
            raise ValueError(
                "independent_review_id is required when changing an existing expected string count"
            )
        independent_review = None
        if independent_review_id is not None:
            independent_review = _saved_observation(store, task_id, ledger, independent_review_id)
            if independent_review["count"] != count:
                raise ValueError("independent review count does not match the requested string count")

        entry = {
            "revision": len(revisions) + 1,
            "count": count,
            "previous_count": previous,
            "external_expected": external_expected,
            "unit_id": unit_id,
            "source_ref": source_ref,
            "basis": basis,
            "difference_basis": difference_basis,
            "independent_review": independent_review,
        }
        updated = [*revisions, entry]
        document = {"schema_version": SCHEMA_VERSION, "revisions": updated, "digest": _digest(updated)}
        validate_record(ledger, document, external_expected, store=store, task_id=task_id)
        write_json_atomic(record_path(store, task_id), document)
        return {
            "count": count,
            "effective_expected": count,
            "external_expected": external_expected,
            "previous_count": previous,
            "revision": entry["revision"],
            "changed": previous is not None and previous != count,
            "unit_id": unit_id,
            "source_ref": source_ref,
            "basis": basis,
            "difference_basis": difference_basis,
            "independent_review": independent_review,
            "digest": document["digest"],
        }
