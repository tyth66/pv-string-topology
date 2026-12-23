"""Station-level acceptance aggregation must not hide missing booklets."""

from pv_agent import acceptance


def _complete_report():
    return {
        "required_fields": 2, "reviewed_fields": 2, "confirmed_fields": 2,
        "inferred_fields": 0, "unresolved_fields": 0, "missing_fields": 0,
        "review_complete": True, "affected_strings": 0, "open_issues": 0,
        "missing": [], "missing_group_count": 0,
    }


def test_station_acceptance_is_incomplete_when_a_booklet_report_is_missing(tmp_path, monkeypatch):
    root = tmp_path / "station"
    (root / "booklets" / "booklet-1").mkdir(parents=True)
    (root / "booklets" / "booklet-2").mkdir()
    monkeypatch.setattr(
        acceptance, "_booklet_acceptance",
        lambda path, **kwargs: _complete_report() if path.name == "booklet-1" else None,
    )

    result = acceptance.acceptance_for_root(root)

    assert result["review_complete"] is False
    assert result["missing_booklets"] == ["booklet-2"]
    assert result["booklets_total"] == 2
    assert result["booklets_reported"] == 1
    assert result["booklets"]["booklet-2"] == {"state": "missing", "review_complete": False}


def test_station_acceptance_uses_the_formal_booklet_list(tmp_path, monkeypatch):
    root = tmp_path / "station"
    (root / "booklets" / "booklet-1").mkdir(parents=True)
    monkeypatch.setattr(
        acceptance, "_booklet_acceptance",
        lambda path, **kwargs: _complete_report() if path.name == "booklet-1" else None,
    )

    result = acceptance.acceptance_for_root(root, booklet_ids=["booklet-1", "booklet-3"])

    assert result["review_complete"] is False
    assert result["missing_booklets"] == ["booklet-3"]
    assert result["booklets"]["booklet-1"]["review_complete"] is True
    assert result["booklets"]["booklet-3"] == {"state": "missing", "review_complete": False}


def test_single_booklet_acceptance_is_returned_directly(tmp_path, monkeypatch):
    root = tmp_path / "booklet"
    root.mkdir()
    monkeypatch.setattr(acceptance, "_booklet_acceptance", lambda path, **kwargs: _complete_report())

    assert acceptance.acceptance_for_root(root)["review_complete"] is True


def test_jointly_extracted_booklets_are_covered_by_one_workspace(tmp_path, monkeypatch):
    root = tmp_path / "station"
    (root / "booklets" / "dc").mkdir(parents=True)
    version = "v-joint"
    (root / "station_progress.json").write_text(
        f'{{"phase": "merged", "booklets": {{'
        f'"table": {{"status": "completed", "version": "{version}"}}, '
        f'"dc": {{"status": "completed", "version": "{version}"}}}}}}',
        encoding="utf-8",
    )
    monkeypatch.setattr(
        acceptance, "_booklet_acceptance",
        lambda path, **kwargs: _complete_report() if path.name == "dc" else None,
    )

    result = acceptance.acceptance_for_root(root, booklet_ids=["table", "dc"])

    assert result["review_complete"] is True
    assert result["missing_booklets"] == []
    assert result["booklets_total"] == 2
    assert result["booklets_reported"] == 2
    assert result["booklets"]["table"] == {
        "state": "covered", "version": version, "covered_by": ["dc"], "review_complete": True,
    }


def test_joint_coverage_requires_a_matching_completed_version(tmp_path, monkeypatch):
    root = tmp_path / "station"
    (root / "booklets" / "dc").mkdir(parents=True)
    (root / "station_progress.json").write_text(
        '{"phase": "merged", "booklets": {'
        '"table": {"status": "completed", "version": "old"}, '
        '"dc": {"status": "completed", "version": "new"}}}',
        encoding="utf-8",
    )
    monkeypatch.setattr(
        acceptance, "_booklet_acceptance",
        lambda path, **kwargs: _complete_report() if path.name == "dc" else None,
    )

    result = acceptance.acceptance_for_root(root, booklet_ids=["table", "dc"])

    assert result["review_complete"] is False
    assert result["missing_booklets"] == ["table"]
