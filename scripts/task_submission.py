"""Recover an interrupted MCP submission under the task directory lock."""

from contextlib import contextmanager
from pathlib import Path
from shutil import copy2, copytree
from tempfile import TemporaryDirectory

from compile_topology import write_json
from extract_topology import WORK_PRODUCTS, replace_generated
from run_topology import PRODUCTS, locked_directory, read


ENGINE = Path("result/work/engine")
ENGINE_STATE = (*PRODUCTS.values(), *(f"work/{name}" for name in WORK_PRODUCTS))
PREPARING = ".submission-preparing"
PENDING = ".submission-pending"
CLEANUP = ".submission-cleanup"
CANDIDATE = ".submission-task.json"


def copy_submission_path(path: Path, target: Path) -> None:
    if path.is_symlink():
        target.parent.mkdir(parents=True, exist_ok=True)
        target.symlink_to(path.readlink())
    elif path.is_dir():
        copytree(path, target, symlinks=True)
    elif path.is_file():
        target.parent.mkdir(parents=True, exist_ok=True)
        copy2(path, target)


def result_paths(directory: Path) -> set[Path]:
    """Mutable task outputs. The engine's keyed preparations and conversion are reusable."""
    result = directory / "result"
    work = result / "work"
    paths = {path for path in result.iterdir() if path.name not in ("work", "publications")}
    if work.is_dir():
        paths.update(path for path in work.iterdir() if path.name != "engine")
    paths.update(directory / ENGINE / name for name in ENGINE_STATE)
    paths.update(directory / name for name in ("task.json", "task.json.tmp"))
    return paths


def result_snapshot(directory: Path, backup: Path) -> tuple[set[Path], set[Path]]:
    publications = directory / "result/publications"
    paths = result_paths(directory)
    for path in paths:
        target = backup / path.relative_to(directory)
        copy_submission_path(path, target)
    return paths, set(publications.iterdir()) if publications.is_dir() else set()


def restore_result(directory: Path, backup: Path, paths: set[Path], publications_before: set[Path]) -> None:
    # Restore from copies so an interruption during recovery can be retried using the same snapshot.
    with TemporaryDirectory(dir=backup) as tmp:
        stage = Path(tmp)
        for path in result_paths(directory) | paths:
            relative = path.relative_to(directory)
            replacement = stage / relative
            copy_submission_path(backup / relative, replacement)
            if (replacement.is_file() or replacement.is_symlink()) and (path.is_symlink() or not path.is_dir()):
                replacement.replace(path)
            else:
                replace_generated(path, replacement)
    publications = directory / "result/publications"
    if publications.is_dir():
        for path in set(publications.iterdir()) - publications_before:
            replace_generated(path)


def commit_submission(directory: Path) -> None:
    """Make the state and request receipt visible together to the next lock holder."""
    (directory / PENDING).replace(directory / CLEANUP)


def recover_submission(directory: Path) -> None:
    replace_generated(directory / PREPARING)
    replace_generated(directory / CLEANUP)
    pending = directory / PENDING
    if pending.is_dir():
        journal = read(pending / "journal.json")
        restore_result(directory, pending / "backup",
                       {directory / name for name in journal["paths"]},
                       {directory / name for name in journal["publications"]})
        for name in journal["attachments"]:
            (directory / name).unlink(missing_ok=True)
            (directory / f"{name}.tmp").unlink(missing_ok=True)
        commit_submission(directory)
        replace_generated(directory / CLEANUP)
    (directory / CANDIDATE).unlink(missing_ok=True)
    (directory / f"{CANDIDATE}.tmp").unlink(missing_ok=True)


@contextmanager
def locked_task(directory: Path):
    with locked_directory(directory):
        recover_submission(directory)
        if not (directory / "task.json").is_file():
            raise ValueError("This task_id does not identify a saved MCP task.")
        yield


@contextmanager
def task_submission(directory: Path, new_attachments):
    """Write the undo journal before the engine can modify any durable state."""
    preparing = directory / PREPARING
    preparing.mkdir()
    try:
        backup = preparing / "backup"
        backup.mkdir()
        paths, publications = result_snapshot(directory, backup)
        write_json(preparing / "journal.json", {
            "paths": sorted(str(path.relative_to(directory)) for path in paths),
            "publications": sorted(str(path.relative_to(directory)) for path in publications),
            "attachments": sorted(path.name for path in new_attachments),
        })
        preparing.replace(directory / PENDING)
        yield directory / CANDIDATE
    finally:
        recover_submission(directory)
