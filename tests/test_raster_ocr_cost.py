from __future__ import annotations

import os
from pathlib import Path
import subprocess

import numpy as np
import pytest

from pv_topology.extract.access import raster_table as rt


@pytest.mark.parametrize(("parent_limit", "expected_limit"), [(None, "2"), ("3", "3")])
def test_ocr_frames_limits_openmp_only_in_child_process(
    monkeypatch: pytest.MonkeyPatch,
    parent_limit: str | None,
    expected_limit: str,
) -> None:
    if parent_limit is None:
        monkeypatch.delenv("OMP_THREAD_LIMIT", raising=False)
    else:
        monkeypatch.setenv("OMP_THREAD_LIMIT", parent_limit)
    calls: list[dict] = []
    output = "\n".join(
        [
            "level\tpage_num\tblock_num\tpar_num\tline_num\tword_num\tleft\ttop\twidth\theight\tconf\ttext",
            "5\t1\t1\t1\t1\t2\t30\t1\t1\t1\t90.0\tW2",
            "5\t1\t1\t1\t1\t1\t10\t1\t1\t1\t95.0\tW1",
            "5\t2\t1\t1\t1\t1\t5\t1\t1\t1\t80.0\tPV02",
        ]
    )

    def fake_run(command: list[str], **kwargs) -> subprocess.CompletedProcess[str]:
        calls.append({"command": command, **kwargs})
        assert Path(command[1]).is_file()
        return subprocess.CompletedProcess(command, 0, stdout=output, stderr="")

    monkeypatch.setattr(rt.shutil, "which", lambda _name: "/usr/bin/tesseract")
    monkeypatch.setattr(rt.subprocess, "run", fake_run)
    frames = [
        ("cell-0", np.full((8, 12), 255, dtype=np.uint8)),
        ("cell-1", np.full((8, 12), 0, dtype=np.uint8)),
    ]

    result, error = rt._ocr_frames(
        frames,
        language="eng",
        whitelist="PV0123456789",
        psm="7",
        timeout=17,
    )

    assert error is None
    assert result == {"cell-0": "W1 W2", "cell-1": "PV02"}
    assert len(calls) == 1
    call = calls[0]
    assert call["command"] == [
        "/usr/bin/tesseract",
        call["command"][1],
        "stdout",
        "-l",
        "eng",
        "--psm",
        "7",
        "tsv",
        "-c",
        "tessedit_char_whitelist=PV0123456789",
    ]
    assert call["capture_output"] is True
    assert call["text"] is True
    assert call["timeout"] == 17
    assert call["check"] is False
    assert call["env"]["OMP_THREAD_LIMIT"] == expected_limit
    assert os.environ.get("OMP_THREAD_LIMIT") == parent_limit
    assert not Path(call["command"][1]).exists()


def test_scope_and_failures_do_not_leak_between_calibration_and_extraction(tmp_path, monkeypatch):
    from pv_topology.extract.access.pdf_tables import raster_page_access
    from pv_topology.extract.sources import clear_source_caches

    path = tmp_path / "book.pdf"
    path.write_bytes(b"original")
    calls = []

    def read(drawing, page):
        calls.append((drawing.read_bytes(), page))
        if len(calls) == 1:
            return None
        ref = dict(page=page, bbox=[0, 0, 100, 40])
        return dict(rows=[dict(source_ref=ref, string_id="I1-01")],
                    unresolved=["unreadable"] if len(calls) == 2 else [])

    monkeypatch.setattr(rt, "raster_access", read)
    assert raster_page_access(path, 1, "main") is None
    assert raster_page_access(path, 1, "main")["unresolved"]
    early = raster_page_access(path, 1, "main", "region1", "P1")
    early["rows"][0]["string_id"] = "changed"
    second = raster_page_access(path, 1, "ref1", unit_id="U1")
    assert len(calls) == 3
    assert second["rows"] == [dict(string_id="I1-01", source_ref=dict(
        page=1, bbox=[0, 0, 100, 40], source_id="ref1", unit_id="U1"))]
    raster_page_access(path, 2, "main")
    path.write_bytes(b"updated page")
    raster_page_access(path, 1, "main")
    clear_source_caches()
    raster_page_access(path, 1, "main")
    assert calls[3:] == [(b"original", 2), (b"updated page", 1), (b"updated page", 1)]
