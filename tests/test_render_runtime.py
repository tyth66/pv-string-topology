"""Exercise bounded render resources, cancellation and real local runtime cleanup."""

import asyncio
from contextvars import copy_context
import json
import os
from pathlib import Path
import subprocess
import tempfile
import threading
import time

import pytest

from pv_topology.interfaces.local import LocalTools
from pv_topology.tools import booklet


def _install_dwg(monkeypatch, root, body):
    bindir = root / "bin"
    bindir.mkdir(exist_ok=True)
    script = bindir / "dwg2dxf"
    script.write_text("#!/bin/sh\n" + body, encoding="utf-8")
    script.chmod(0o755)
    monkeypatch.setenv("PATH", str(bindir) + os.pathsep + os.environ.get("PATH", ""))
    return script


def _pids(path):
    return [int(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]


def _wait_for_pids(path, count, timeout=3.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if path.is_file() and len(_pids(path)) >= count:
            return True
        time.sleep(0.02)
    return False


def _wait_until_gone(pid, timeout=3.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return True
        time.sleep(0.02)
    return False


def test_convert_dwg_runs_external_command_and_reports_failure(monkeypatch, tmp_path):
    source = tmp_path / "drawing.dwg"
    source.write_bytes(b"dwg")
    output = tmp_path / "output"
    output.mkdir()
    _install_dwg(monkeypatch, tmp_path, """
out=
while [ "$#" -gt 0 ]; do
    if [ "$1" = "-o" ]; then
        shift
        out="$1"
    fi
    shift
done
printf 'converted' > "$out"
echo conversion-complete
""")

    target = booklet._convert_dwg(source, output)

    assert target.read_text(encoding="utf-8") == "converted"
    assert "conversion-complete" in (output / "conversion.log").read_text(encoding="utf-8")

    _install_dwg(monkeypatch, tmp_path, "echo broken >&2\nexit 7\n")
    with pytest.raises(subprocess.CalledProcessError) as error:
        booklet._convert_dwg(source, output)
    assert error.value.returncode == 7


@pytest.mark.skipif(os.name != "posix", reason="process-group cleanup is POSIX")
def test_convert_dwg_uses_remaining_deadline_and_stops_process_group(monkeypatch, tmp_path):
    monkeypatch.setattr(booklet, "_DWG_STOP_GRACE_SECONDS", 0.1)
    pid_file = tmp_path / "converted.pid"
    monkeypatch.setenv("DWG_TEST_PID_FILE", str(pid_file))
    _install_dwg(monkeypatch, tmp_path, f"""
trap '' TERM
echo $$ > "{pid_file}"
sleep 30 &
echo $! >> "{pid_file}"
wait
""")
    source = tmp_path / "drawing.dwg"
    source.write_bytes(b"dwg")
    output = tmp_path / "output"
    output.mkdir()

    started = time.monotonic()
    with booklet._discovery_budget(time.monotonic() + 0.3) as cancellation:
        with pytest.raises(TimeoutError, match="timed out"):
            booklet._convert_dwg(source, output)
    elapsed = time.monotonic() - started

    assert elapsed < 1.5
    assert cancellation.is_set()
    assert _wait_for_pids(pid_file, 2), "converted process tree was never started"
    assert all(_wait_until_gone(pid) for pid in _pids(pid_file))


@pytest.mark.skipif(os.name != "posix", reason="process-group cleanup is POSIX")
def test_convert_dwg_cancel_event_stops_running_process(monkeypatch, tmp_path):
    monkeypatch.setattr(booklet, "_DWG_STOP_GRACE_SECONDS", 0.1)
    pid_file = tmp_path / "cancelled.pid"
    _install_dwg(monkeypatch, tmp_path, f"""
echo $$ > "{pid_file}"
sleep 30 &
echo $! >> "{pid_file}"
wait
""")
    source = tmp_path / "drawing.dwg"
    source.write_bytes(b"dwg")
    output = tmp_path / "output"
    output.mkdir()
    errors = []

    with booklet._discovery_budget(time.monotonic() + 10) as cancellation:
        context = copy_context()

        def convert():
            try:
                booklet._convert_dwg(source, output)
            except BaseException as error:
                errors.append(error)

        thread = threading.Thread(target=context.run, args=(convert,))
        thread.start()
        assert _wait_for_pids(pid_file, 2), "converted process tree was never started"
        cancellation.set()
        thread.join(timeout=3)

    assert not thread.is_alive()
    assert len(errors) == 1 and isinstance(errors[0], TimeoutError)
    assert "cancelled" in str(errors[0])
    assert all(_wait_until_gone(pid) for pid in _pids(pid_file))


def test_local_tools_exit_waits_for_running_worker_before_cleanup(tmp_path):
    async def exercise():
        client = LocalTools(tmp_path)
        temporary = tempfile.TemporaryDirectory()
        client.temp = temporary
        started = threading.Event()
        release = threading.Event()
        finished = threading.Event()
        shutdown_started = threading.Event()

        def write_late():
            started.set()
            release.wait(timeout=5)
            (Path(temporary.name) / "late.txt").write_text("saved", encoding="utf-8")
            finished.set()

        client.trial = asyncio.create_task(client.run(write_late))
        original_shutdown = client.executor.shutdown

        def shutdown(*args, **kwargs):
            shutdown_started.set()
            return original_shutdown(*args, **kwargs)

        client.executor.shutdown = shutdown

        async def scope():
            async with client:
                await asyncio.to_thread(started.wait, 2)

        principal = asyncio.create_task(scope())
        try:
            assert await asyncio.to_thread(shutdown_started.wait, 2)
            principal.cancel()
            asyncio.get_running_loop().call_later(0.15, release.set)
            with pytest.raises(asyncio.CancelledError):
                await principal
            assert finished.is_set()
            assert not Path(temporary.name).exists()
        finally:
            release.set()
            if not principal.done():
                await asyncio.gather(principal, return_exceptions=True)
            await asyncio.to_thread(client.executor.shutdown, wait=True)
            temporary.cleanup()

    asyncio.run(exercise())


def test_gateway_bind_passes_task_deadline_to_local_discovery(tmp_path):
    pytest.importorskip("jsonschema")
    pytest.importorskip("langchain_core")
    pytest.importorskip("opentelemetry")
    pytest.importorskip("opensandbox")
    pytest.importorskip("pydantic_settings")
    pytest.importorskip("mcp")
    from pv_agent.gateway import Gateway
    from pv_agent.settings import AgentSettings

    class CapturedDiscovery(RuntimeError):
        pass

    source = tmp_path / "book.pdf"
    source.write_bytes(b"%PDF-1.4\n")
    budget_path = tmp_path / "task_budget.json"
    budget_path.write_text(json.dumps({"started_at": time.time() - 10}), encoding="utf-8")
    settings = AgentSettings(_env_file=None, task_timeout_seconds=30,
                             job_started_at=time.time() - 100)

    async def exercise():
        captured = {}
        client = LocalTools(tmp_path)

        def capture_discovery(source, reference_sources=None, label_pattern=None, semantic_profile=None):
            captured["deadline"] = booklet._DISCOVERY_DEADLINE.get()
            captured["cancellation"] = booklet._DISCOVERY_CANCEL.get()
            raise CapturedDiscovery()

        client.functions["discover"] = capture_discovery
        async with client:
            gateway = Gateway(tmp_path, client, settings, None, lambda *_: None)
            before = time.monotonic()
            with pytest.raises(CapturedDiscovery):
                await gateway.bind("book.pdf", {})
            remaining = captured["deadline"] - before
            assert 18.0 < remaining <= 21.0
            assert captured["cancellation"].is_set()

            budget_path.write_text(json.dumps({"started_at": time.time() - 40}), encoding="utf-8")
            captured.clear()
            with pytest.raises(CapturedDiscovery):
                await gateway.bind("book.pdf", {})
            assert captured["deadline"] < time.monotonic()
            assert captured["cancellation"].is_set()

    asyncio.run(exercise())
