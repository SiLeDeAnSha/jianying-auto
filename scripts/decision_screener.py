#!/usr/bin/env python3
"""Compatibility CLI and import facade for the modular footage screener."""
from __future__ import annotations

import argparse
import base64
import concurrent.futures
import csv
import hashlib
from http.server import BaseHTTPRequestHandler
from http.server import ThreadingHTTPServer
import json
import math
import mimetypes
import os
from pathlib import Path
import re
import shutil
import webbrowser
import subprocess
import sys
import threading
import time
from typing import Any
import urllib.error
import urllib.parse
import urllib.request
if __package__:
    from .jy_core import media_env
else:
    from jy_core import media_env
if __package__:
    from .jy_core import draft_io
else:
    from jy_core import draft_io
from types import ModuleType as _FacadeModule

if __package__:
    from .screener import rubric as _rubric
    from .screener import webui_template as _webui_template
    from .screener import api_proxy as _api_proxy
    from .screener import calibrate as _calibrate
    from .screener import artifacts as _artifacts
    from .screener import server as _server
    from .screener import cli as _cli
else:
    from screener import rubric as _rubric
    from screener import webui_template as _webui_template
    from screener import api_proxy as _api_proxy
    from screener import calibrate as _calibrate
    from screener import artifacts as _artifacts
    from screener import server as _server
    from screener import cli as _cli

_MODULES = (_rubric, _webui_template, _api_proxy, _calibrate, _artifacts, _server, _cli)
_LEGACY_NAMES = (
    'IS_WIN',
    'IS_MAC',
    'DECISIONS_ENDPOINT',
    'FILES_UPLOAD_ENDPOINT',
    'FILES_BASE_ENDPOINT',
    'VIDEO_EXTS',
    'TIER_TO_QUALITY',
    '_FFMPEG_SEM',
    '_HWACCELS_CACHE',
    '_HWACCELS_LOCK',
    '_load_machine_profile_tier',
    '_detect_win_hwaccels',
    '_ffmpeg_subprocess_kwargs',
    'DEFAULT_RUBRIC_JSON',
    'DEFAULT_REVIEW_HTML_TEMPLATE',
    'find_binary',
    '_fps_value',
    'slowmo_hint',
    'probe_video_meta',
    'build_catalog_updates',
    'fmt_tc',
    'resolve_api_key',
    'load_rubric',
    'build_api_questions',
    'stretch_score_1_5',
    'normalize_rest_answers',
    'DETAIL_TAG_PATTERN',
    '_intentional_detail',
    '_detail_needs_review',
    'compute_preset_score',
    'map_to_catalog_shot_type',
    'extract_decision_tags',
    '_http_json_request',
    '_upload_via_files_api',
    '_delete_uploaded_file',
    'build_proxy_and_thumb',
    '_source_version',
    '_resume_tasks',
    'evaluate_task',
    'expand_catalog_tasks',
    'export_artifacts',
    'apply_decisions_to_catalog',
    'screen_catalog_clips',
    '_path_token',
    '_extract_selected_paths_from_draft',
    '_resolve_calibration_sources',
    'calibrate_preset_from_draft',
    '_collect_dir_videos',
    '_expand_dir_tasks',
    'cmd_screen',
    'cmd_recompute',
    'cmd_calibrate',
    'cmd_dump_rubric',
    '_list_runs',
    '_find_proxy_for_item',
    'create_webui_server',
    'cmd_serve',
    'build_parser',
    'main',

)
_OWNERS = {
    'IS_WIN': _api_proxy,
    'IS_MAC': _api_proxy,
    'DECISIONS_ENDPOINT': _api_proxy,
    'FILES_UPLOAD_ENDPOINT': _api_proxy,
    'FILES_BASE_ENDPOINT': _api_proxy,
    'VIDEO_EXTS': _api_proxy,
    'TIER_TO_QUALITY': _rubric,
    '_FFMPEG_SEM': _api_proxy,
    '_HWACCELS_CACHE': _api_proxy,
    '_HWACCELS_LOCK': _api_proxy,
    '_load_machine_profile_tier': _api_proxy,
    '_detect_win_hwaccels': _api_proxy,
    '_ffmpeg_subprocess_kwargs': _api_proxy,
    'DEFAULT_RUBRIC_JSON': _rubric,
    'DEFAULT_REVIEW_HTML_TEMPLATE': _webui_template,
    'find_binary': _api_proxy,
    '_fps_value': _rubric,
    'slowmo_hint': _rubric,
    'probe_video_meta': _api_proxy,
    'build_catalog_updates': _calibrate,
    'fmt_tc': _rubric,
    'resolve_api_key': _api_proxy,
    'load_rubric': _rubric,
    'build_api_questions': _rubric,
    'stretch_score_1_5': _rubric,
    'normalize_rest_answers': _rubric,
    'DETAIL_TAG_PATTERN': _rubric,
    '_intentional_detail': _rubric,
    '_detail_needs_review': _rubric,
    'compute_preset_score': _rubric,
    'map_to_catalog_shot_type': _rubric,
    'extract_decision_tags': _rubric,
    '_http_json_request': _api_proxy,
    '_upload_via_files_api': _api_proxy,
    '_delete_uploaded_file': _api_proxy,
    'build_proxy_and_thumb': _api_proxy,
    '_source_version': _api_proxy,
    '_resume_tasks': _api_proxy,
    'evaluate_task': _api_proxy,
    'expand_catalog_tasks': _calibrate,
    'export_artifacts': _artifacts,
    'apply_decisions_to_catalog': _calibrate,
    'screen_catalog_clips': _calibrate,
    '_path_token': _calibrate,
    '_extract_selected_paths_from_draft': _calibrate,
    '_resolve_calibration_sources': _calibrate,
    'calibrate_preset_from_draft': _calibrate,
    '_collect_dir_videos': _calibrate,
    '_expand_dir_tasks': _calibrate,
    'cmd_screen': _cli,
    'cmd_recompute': _cli,
    'cmd_calibrate': _cli,
    'cmd_dump_rubric': _cli,
    '_list_runs': _server,
    '_find_proxy_for_item': _server,
    'create_webui_server': _server,
    'cmd_serve': _server,
    'build_parser': _cli,
    'main': _cli,
}

# Globals of imported functions belong to their original submodule. Keep
# the old patch points coherent for callers that monkeypatch the facade.
class _DecisionScreenerFacade(_FacadeModule):
    def __getattribute__(self, name):
        if name in _OWNERS:
            return getattr(_OWNERS[name], name)
        return super().__getattribute__(name)

    def __setattr__(self, name, value):
        for module in _BINDINGS.get(name, ()):
            setattr(module, name, value)
        super().__setattr__(name, value)

    def __delattr__(self, name):
        for module in _BINDINGS.get(name, ()):
            if name in vars(module):
                delattr(module, name)
        if name in vars(self):
            super().__delattr__(name)

    def __dir__(self):
        return sorted(set(super().__dir__()) | _OWNERS.keys())


_LEGACY_IMPORT_NAMES = ('argparse', 'base64', 'concurrent', 'csv', 'hashlib', 'BaseHTTPRequestHandler', 'ThreadingHTTPServer', 'json', 'math', 'mimetypes', 'os', 'Path', 're', 'shutil', 'webbrowser', 'subprocess', 'sys', 'threading', 'time', 'Any', 'urllib', 'media_env', 'draft_io')
# New Python callers should rely only on the documented contract, not the historical
# wildcard export list. Keep the latter (including standard-library imports) unchanged.
STABLE_API_NAMES = (
    "load_rubric",
    "compute_preset_score",
    "slowmo_hint",
    "probe_video_meta",
    "build_catalog_updates",
    "apply_decisions_to_catalog",
    "expand_catalog_tasks",
    "screen_catalog_clips",
    "calibrate_preset_from_draft",
    "export_artifacts",
    "create_webui_server",
    "build_parser",
    "main",
)
LEGACY_ONLY_NAMES = tuple(
    name for name in (*_LEGACY_NAMES, *_LEGACY_IMPORT_NAMES) if name not in STABLE_API_NAMES
)

__all__ = [name for name in (*_LEGACY_NAMES, *_LEGACY_IMPORT_NAMES) if not name.startswith("_")]
_BINDINGS = {name: tuple(module for module in _MODULES if name in vars(module))
             for name in (*_LEGACY_NAMES, *_LEGACY_IMPORT_NAMES)}
if __name__ in sys.modules:
    sys.modules[__name__].__class__ = _DecisionScreenerFacade
else:
    globals().update({name: getattr(module, name) for name, module in _OWNERS.items()})

if __name__ == "__main__":
    raise SystemExit(_cli.main())
