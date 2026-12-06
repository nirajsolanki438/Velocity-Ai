"""Atomic, dependency-free persistence for automatic job records."""

import json
import os
import tempfile
import threading
from pathlib import Path
from typing import Any, Dict, List

from backend.models.schemas import ClipJob
from backend.paths import JOB_STORE_PATH


class JobStore:
    VERSION = 1

    def __init__(self, path: str | Path = JOB_STORE_PATH):
        self.path = Path(path)
        self._lock = threading.RLock()
        self._legacy_manual_jobs: List[Dict[str, Any]] = []

    def load(self) -> Dict[str, ClipJob]:
        with self._lock:
            if not self.path.exists():
                return {}
            try:
                payload = json.loads(self.path.read_text(encoding="utf-8"))
                if payload.get("version") != self.VERSION:
                    raise ValueError(f"unsupported job store version: {payload.get('version')}")
                ai_jobs = {
                    item["id"]: ClipJob.model_validate(item)
                    for item in payload.get("jobs", [])
                }
                # Preserve any historical manual_jobs entries passively on disk without loading them into runtime state.
                legacy_manual = payload.get("manual_jobs", [])
                self._legacy_manual_jobs = legacy_manual if isinstance(legacy_manual, list) else []
                return ai_jobs
            except Exception as exc:
                raise RuntimeError(f"Could not restore job records from {self.path}: {exc}") from exc

    def save(self, jobs: Dict[str, ClipJob]) -> None:
        with self._lock:
            payload: Dict[str, Any] = {
                "version": self.VERSION,
                "jobs": [job.model_dump(mode="json") for job in jobs.values()],
            }
            if self._legacy_manual_jobs:
                payload["manual_jobs"] = self._legacy_manual_jobs
            data = json.dumps(payload, ensure_ascii=False, indent=2)
            self.path.parent.mkdir(parents=True, exist_ok=True)
            fd, temp_name = tempfile.mkstemp(
                prefix=f"{self.path.name}.", suffix=".tmp", dir=str(self.path.parent)
            )
            try:
                with os.fdopen(fd, "w", encoding="utf-8") as stream:
                    stream.write(data)
                    stream.flush()
                    os.fsync(stream.fileno())
                os.replace(temp_name, self.path)
            except Exception:
                try:
                    os.unlink(temp_name)
                except OSError:
                    pass
                raise
