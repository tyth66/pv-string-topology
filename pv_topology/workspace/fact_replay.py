"""Content-addressed replay artifacts in worker-owned directories, never in the Pi workspace."""
from dataclasses import asdict
from hashlib import sha256
import json
from pathlib import Path
from tempfile import TemporaryDirectory

from pv_topology.contracts.facts import parse_replay_output
from pv_topology.workflow.fact_replay import ReplayRecord


def load_replay(folder: Path) -> tuple[ReplayRecord, bytes]:
    raw = parse_replay_output((folder / "replay.json").read_bytes())
    if "bindings" in raw:
        raise ValueError("REPLAY_BINDING: obsolete proof, run clean replay again")
    try:
        replay = ReplayRecord(**raw)
    except TypeError as exc:
        raise ValueError("REPLAY_CORRUPTED") from exc
    if not isinstance(replay.results, dict) or not all(isinstance(v, dict) for v in replay.results.values()):
        raise ValueError("REPLAY_CORRUPTED")
    scripts = (folder / "scripts.tar.gz").read_bytes()
    if replay.replay_id != folder.name or sha256(scripts).hexdigest() != replay.scripts_sha256:
        raise ValueError("REPLAY_CORRUPTED")
    return replay, scripts


def save_replay(root: Path, replay: ReplayRecord, scripts: bytes):
    folder = root / "fact-replays" / replay.replay_id
    folder.mkdir(parents=True, exist_ok=True)
    metadata = json.dumps(asdict(replay), ensure_ascii=False, allow_nan=False, sort_keys=True, indent=2).encode()
    with TemporaryDirectory(dir=folder) as tmp:
        for name, contents in (("scripts.tar.gz", scripts), ("replay.json", metadata)):
            staged = Path(tmp) / name
            staged.write_bytes(contents)
            target = folder / name
            try:
                target.hardlink_to(staged)
            except FileExistsError:
                if target.read_bytes() != contents:
                    raise ValueError("REPLAY_CORRUPTED") from None
