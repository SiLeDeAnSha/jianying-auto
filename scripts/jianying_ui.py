#!/usr/bin/env python3
"""Flue-style zero-token local CLI bridge for JianYing Pro (macOS & Windows) via cua-driver.

Thin backward-compatible CLI entrypoint and facade over the modular `scripts/jy_ui/` package:
  - jy_ui.core      : platform detection, Focus-Guard cross-process lock, cua-driver IPC, window lifecycle
  - jy_ui.timeline  : draft opening (macOS AX & Win11 WinRT OCR), seek/zoom/preview, clip selection
  - jy_ui.export    : CUA / WinRT OCR / pyjianying export, backup/rollback, ffprobe verification
  - jy_ui.inspector : right-panel controls, stabilization, SpinBox params, online resources & commercial OCR
  - jy_ui.batch     : declarative batch runner, atomic checkpoints, draft identity guard & CLI parser

All subcommands emit a single JSON object to stdout and exit 0 on success, non-zero on failure.
"""
from __future__ import annotations

import os
from pathlib import Path
import subprocess
import sys
import time
import types
from typing import Any

# Ensure `scripts/` is on sys.path whether executed directly (`python scripts/jianying_ui.py`)
# or imported as `import jianying_ui` / `import scripts.jianying_ui`.
_SCRIPTS_DIR = str(Path(__file__).resolve().parent)
if _SCRIPTS_DIR not in sys.path:
    sys.path.insert(0, _SCRIPTS_DIR)

from jy_ui import batch, core, export, inspector, timeline  # noqa: E402

_SUBMODULES: tuple[types.ModuleType, ...] = (core, timeline, export, inspector, batch)
_OWNER: dict[str, types.ModuleType] = {}
for _mod in _SUBMODULES:
    for _name, _val in _mod.__dict__.items():
        if _name.startswith("__") and _name.endswith("__"):
            continue
        if isinstance(_val, types.ModuleType):
            continue
        # First-defined submodule in the acyclic DAG owns the canonical symbol
        _OWNER.setdefault(_name, _mod)


class _JianyingUIFacade(types.ModuleType):
    """Module proxy keeping `import jianying_ui as ui` and `mock.patch.object(ui, ...)` synced across jy_ui/*."""

    def __getattribute__(self, name: str) -> Any:
        if name in _OWNER:
            return getattr(_OWNER[name], name)
        return super().__getattribute__(name)

    def __setattr__(self, name: str, value: Any) -> None:
        if name in _OWNER:
            for mod in _SUBMODULES:
                if name in mod.__dict__:
                    setattr(mod, name, value)
            super().__setattr__(name, value)
            return
        super().__setattr__(name, value)

    def __delattr__(self, name: str) -> None:
        if name in _OWNER:
            for mod in _SUBMODULES:
                if name in mod.__dict__:
                    delattr(mod, name)
            if name in self.__dict__:
                super().__delattr__(name)
            return
        super().__delattr__(name)

    def __dir__(self) -> list[str]:
        return sorted(set(super().__dir__()) | set(_OWNER))


if __name__ != "__main__":
    _proxy = _JianyingUIFacade(__name__, __doc__)
    _proxy.__file__ = __file__
    _proxy.__package__ = __package__
    _proxy.__spec__ = __spec__
    for _k, _owner_mod in _OWNER.items():
        types.ModuleType.__setattr__(_proxy, _k, getattr(_owner_mod, _k))
    _proxy.os = os
    _proxy.sys = sys
    _proxy.time = time
    _proxy.subprocess = subprocess
    _proxy.core = core
    _proxy.timeline = timeline
    _proxy.export = export
    _proxy.inspector = inspector
    _proxy.batch = batch
    sys.modules[__name__] = _proxy
else:
    raise SystemExit(batch.main())
