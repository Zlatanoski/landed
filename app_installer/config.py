"""User settings from config.json. All keys are optional."""

from __future__ import annotations

import json
from dataclasses import dataclass

from app_installer.paths import Paths

_MAX_CONFIG_BYTES = 64 * 1024


@dataclass(frozen=True)
class Config:
    max_archive_bytes: int = 10 * 2**30
    desktop_copy_default: bool = True

    @classmethod
    def load(cls, paths: Paths) -> "Config":
        """Read config.json; a missing or invalid file (or value) gives the default."""
        try:
            # is_file() first: opening a FIFO would block.
            if not paths.config_file.is_file():
                return cls()
            with paths.config_file.open("rb") as handle:
                raw = handle.read(_MAX_CONFIG_BYTES + 1)
            if len(raw) > _MAX_CONFIG_BYTES:
                return cls()
            data = json.loads(raw.decode("utf-8"))
        except (OSError, ValueError, RecursionError):
            return cls()
        if not isinstance(data, dict):
            return cls()

        values: dict[str, int | bool] = {}
        limit = data.get("max_archive_bytes")
        # bool is a subclass of int, so compare the exact type.
        if type(limit) is int and limit > 0:
            values["max_archive_bytes"] = limit
        desktop = data.get("desktop_copy_default")
        if type(desktop) is bool:
            values["desktop_copy_default"] = desktop
        return cls(**values)
