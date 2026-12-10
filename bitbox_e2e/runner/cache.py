"""Run records on disk, and a cache of completed runs keyed by flow and twin."""

import hashlib
import os
import threading
from pathlib import Path
from typing import Self

from pydantic import TypeAdapter, ValidationError

from bitbox_e2e.domain import FlowId, RunRecord, TwinConfig
from bitbox_e2e.domain.settings import Settings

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


class ContentCache:
    """Completed run records, one file per (flow, twin, bundle format)."""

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
        return self._root / flow.value / f"{self.key(flow, twin)}.json"

    def load(self, flow: FlowId, twin: TwinConfig) -> RunRecord | None:
        try:
            return _RECORD.validate_json(self.path_for(flow, twin).read_bytes())
        except FileNotFoundError:
            return None
        except ValidationError:  # truncated, corrupt or from an incompatible harness
            return None

    def store(self, record: RunRecord) -> Path:
        return write_run_record(self.path_for(record.flow, record.twin), record)
