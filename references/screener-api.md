# Decision screener compatibility facade

Use `python scripts/decision_screener.py` for automation from the shell, or import from
`scripts.decision_screener` from the repo root. The historical `import decision_screener`
with `scripts/` on `sys.path` remains supported. The files under `scripts/screener/` are
implementation modules, not import paths for new integrations.

## Stable command-line surface

The retained commands are `screen`, `recompute`, `calibrate`, `dump-rubric`, and `serve`.
Use the command's `--help` for its flags and [the screening guide](decision-screening.md)
for a workflow. This facade does not rename flags, change result JSON, or intercept the CLI.

- `screen` analyzes footage selected from a directory or catalog. It can send MP4 proxies
  (including source audio when present) to Gemini. Treat it as a network operation even
  when using a small proxy or the lite profile.
- `recompute` reranks a saved `raw_decisions.json` locally. Optional FPS probing reads local
  media headers, and the command does not invoke Gemini.
- `calibrate` compares saved decisions with a finished draft or plan and does not invoke
  Gemini. `dump-rubric` is also offline.
- `serve` starts the local review UI. Browsing existing runs is local; launching a scan
  from that UI can invoke Gemini. Keep the server on loopback unless you intentionally
  want to expose it. Its internal HTTP routes and HTML are not extension points.

## Stable Python names

`STABLE_API_NAMES` lists the supported imports below. It is an explicit inventory, not a
second wildcard export policy. Import symbols from the facade; e.g.:

```python
from scripts.decision_screener import compute_preset_score, load_rubric

rubric = load_rubric()
# item is one entry from a saved raw_decisions.json.
rank = compute_preset_score(item, rubric, "event_recap")
```

| Import | Input/output and effects |
| --- | --- |
| `load_rubric(rubric_path=None, addon_path=None)` | Load built-in or local JSON scoring rules and optional additions as a dict. |
| `compute_preset_score(item, rubric, preset_name)` | Score one existing decision dict locally; returns the score, tier and explanation fields. |
| `slowmo_hint(src_fps, timeline_fps=30)` | Read-only timing advice, including `can_slowmo` and suggested speed. |
| `probe_video_meta(path, ffprobe_bin)` | Read local video metadata with the supplied ffprobe executable. |
| `build_catalog_updates(items, rubric, preset_name, auto_exclude_d=True)` | Build annotation records from existing decisions. Does not write the catalog. |
| `apply_decisions_to_catalog(catalog, items, rubric, preset_name, ...)` | Merge scores into the passed catalog dict in memory and return merge statistics. |
| `expand_catalog_tasks(clips, ...)` | Build the work list for catalog entries and optionally probe local metadata. Does not screen. |
| `screen_catalog_clips(catalog, rubric, preset_name, out_dir, api_key, ffmpeg_bin, ffprobe_bin, ...)` | Run screening from Python with explicit credentials and binaries; writes output artifacts and can enrich the passed catalog dict. This can invoke Gemini. |
| `calibrate_preset_from_draft(raw_decisions_path, draft_or_plan_path, ...)` | Use saved decisions and local draft/plan data to derive calibration results offline. |
| `export_artifacts(items, rubric, preset_name, out_dir, source_dir, template_path=None)` | Write raw JSON, ranking CSV and review HTML from existing decisions; returns their paths. |
| `create_webui_server(runs_root, host="127.0.0.1", port=8765, rubric_path=None)` | Create the review server. The caller owns starting/stopping it; an explicit scan can invoke Gemini. |
| `build_parser()` / `main()` | Build the existing CLI argument parser or run the CLI using process arguments. |

The support boundary is the names, callable interfaces and roles above. Built-in rubric
weights, rankings for particular footage, vendor request formats, UI internals, and module
ownership can evolve.

## Compatibility-only imports

`LEGACY_ONLY_NAMES` lists the other historical names retained for compatibility. These
include built-in template and rubric text, endpoint and profile constants, score/request
implementation helpers, command handlers (`cmd_*`), test seams such as `evaluate_task` and
`_resume_tasks`, and imported modules/classes (for example `subprocess`, `urllib`, `Path`,
`media_env` and `draft_io`). None are removed or newly recommended for integrations. These
registries are available as explicit facade attributes but are not added to its historical
`__all__`.

The historical wildcard import list and direct private imports remain unchanged. The facade
still obtains delegated functions from their owning modules, without wrapping them, and
monkeypatches on retained names still propagate to bound screener consumers and restore
correctly. That accommodation is for existing callers/tests, not a public plugin hook.
