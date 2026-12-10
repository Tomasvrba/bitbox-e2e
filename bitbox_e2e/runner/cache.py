"""Run records on disk, and a cache of completed runs keyed by flow and twin."""

import hashlib
import os
import shutil
import threading
from pathlib import Path
from typing import Self

from pydantic import TypeAdapter, ValidationError

from bitbox_e2e.domain import FlowId, RunRecord, TwinConfig
from bitbox_e2e.domain.settings import Settings
from bitbox_e2e.workspace import file_lock

__all__ = ["ContentCache", "write_run_record"]

_RECORD: TypeAdapter[RunRecord] = TypeAdapter(RunRecord)


def write_run_record(path: Path, record: RunRecord) -> Path:
    """Writes record to path atomically: readers see the old file or the whole new one."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.tmp-{os.getpid()}-{threading.get_ident()}")
    try:
        tmp.write_bytes(_RECORD.dump_json(record, indent=2))
        tmp.replace(path)
    finally:
        tmp.unlink(missing_ok=True)
    return path


def _evidence_paths(record: RunRecord) -> tuple[Path, ...]:
    """The evidence files a record's steps refer to, relative to its flow directory."""
    names = (name for step in record.steps for name in (*step.device_frames, *step.app_shots))
    paths = tuple(dict.fromkeys(Path(name) for name in names))
    for path in paths:
        if path.is_absolute() or ".." in path.parts:
            raise ValueError(f"evidence path escapes the flow directory: {path}")
    return paths


def _copy_files(paths: tuple[Path, ...], src: Path, dest: Path) -> None:
    for rel in paths:
        if not (src / rel).is_file():
            raise FileNotFoundError(f"evidence file missing: {src / rel}")
        (dest / rel).parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(src / rel, dest / rel)


class ContentCache:
    """Completed runs, one directory per (flow, twin, bundle format): run.json and the evidence
    files its steps refer to, so a hit can rebuild the flow directory anywhere."""

    def __init__(self, root: Path, *, bundle_format: int = 4) -> None:
        self._root = root
        self._bundle_format = bundle_format

    @classmethod
    def from_settings(cls, settings: Settings) -> Self:
        return cls(settings.cache_dir / "runs", bundle_format=settings.bundle_format)

    def key(self, flow: FlowId, twin: TwinConfig) -> str:
        # Sorted refs: the same twin built with its repos in another order is the same twin.
        refs = dict(sorted(twin.refs.items(), key=lambda item: item[0].value))
        canonical = twin.model_copy(update={"refs": refs}).model_dump_json()
        parts = (flow.value, canonical, str(self._bundle_format))
        return hashlib.sha256("\0".join(parts).encode()).hexdigest()

    def path_for(self, flow: FlowId, twin: TwinConfig) -> Path:
        return self._root / flow.value / self.key(flow, twin)

    def load(
        self, flow: FlowId, twin: TwinConfig, *, dest_dir: Path | None = None
    ) -> RunRecord | None:
        """The cached record, its evidence copied into dest_dir; None if any part is missing."""
        entry = self.path_for(flow, twin)
        # Locked so a concurrent store cannot swap the entry between reading and copying.
        with file_lock(entry.with_name(f"{entry.name}.lock")):
            record = self._read(entry)
            if record is not None and dest_dir is not None:
                _copy_files(_evidence_paths(record), entry, dest_dir)
        return record

    @staticmethod
    def _read(entry: Path) -> RunRecord | None:
        # ValidationError: truncated, corrupt or from an incompatible harness.
        # ValueError from _evidence_paths: a tampered entry pointing outside itself.
        try:
            record = _RECORD.validate_json((entry / "run.json").read_bytes())
            complete = all((entry / rel).is_file() for rel in _evidence_paths(record))
        except (FileNotFoundError, IsADirectoryError, ValidationError, ValueError):
            return None
        return record if complete else None

    def store(self, record: RunRecord, *, source_dir: Path | None = None) -> Path:
        """Caches record with the evidence files it refers to, copied from source_dir."""
        evidence = _evidence_paths(record)
        if evidence and source_dir is None:
            raise ValueError("source_dir is required to cache a run with evidence files")
        entry = self.path_for(record.flow, record.twin)
        with file_lock(entry.with_name(f"{entry.name}.lock")):
            stage = entry.with_name(f".{entry.name}.tmp-{os.getpid()}-{threading.get_ident()}")
            shutil.rmtree(stage, ignore_errors=True)
            try:
                if source_dir is not None:
                    _copy_files(evidence, source_dir, stage)
                write_run_record(stage / "run.json", record)
                shutil.rmtree(entry, ignore_errors=True)
                stage.replace(entry)
            finally:
                shutil.rmtree(stage, ignore_errors=True)
        return entry
