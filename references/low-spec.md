# Branch Reference: Low-Spec Mode (`lite`) & First-Run Hardware Wizard

Use this reference whenever a computer has limited hardware (e.g. `<= 10 GB` RAM, `<= 4` logical CPU cores, or integrated GPU with `<= 16 GB` RAM), when `~/.jianying-auto/profile.json` is set to `"lite"`, or when the user explicitly requests lightweight / low-spec operation.

## 1. First-Run Hardware Wizard (Once Per Machine)

Run once on a new machine so the agent can measure real CPU / RAM / GPU / FFmpeg hwaccel capabilities and persist the right tier (`lite` / `standard` / `performance`) to `~/.jianying-auto/profile.json`:

```bash
# Inspect hardware + check whether ~/.jianying-auto/profile.json already exists
python scripts/check_env.py --probe-hardware --json

# Persist chosen tier (auto | lite | standard | performance)
python scripts/check_env.py --init-wizard --set-profile auto --json
```

### Tier Classification Rules

| Tier | Typical Hardware | Default Behavior |
|---|---|---|
| `lite` | RAM `<= 10 GB`, OR CPU `<= 4` cores, OR no discrete GPU / Apple Silicon with `<= 16 GB` RAM | Offline-only drafts (`1080p@30fps`), no `cua-driver`/GUI automation, `decision_screener --low-spec` (`1` worker, `1` low-priority FFmpeg, `360p@0.5fps`), static `review.html`, `pack-draft` / cloud-draft export handoff |
| `standard` | 16 GB Apple Silicon / discrete GPU laptop, or multi-core mid-range machine | Balanced defaults (`3` workers, `480p@1fps`, `1080p@30fps` drafts, full UI automation available) |
| `performance` | `>= 24 GB` RAM + `>= 8` cores + Apple Silicon or discrete GPU | Full power (`6` workers, `480p@2fps`, native source resolution/fps, full UI automation & persistent WebUI) |

- Override anytime via environment variable `JIANYING_AUTO_PROFILE=lite|standard|performance` or re-running `check_env.py --init-wizard --set-profile <tier>`.
- Installers also support one-shot lite setup:
  - macOS / Linux: `./install.sh --lite`
  - Windows PowerShell: `.\install.ps1 -Lite`

## 2. Low-Spec (`lite`) Runtime Guardrails

When the active profile is `lite`:

1. **Waste-clip QC (`decision_screener.py`)**:
   - `decision_screener.py` automatically reads `~/.jianying-auto/profile.json` (or pass `--low-spec` explicitly).
   - Forces `workers=1`, `ffmpeg_concurrency=1`, `-threads 2`, Windows `BELOW_NORMAL_PRIORITY_CLASS` (macOS/Linux `nice +10`), Windows hardware decode auto-probe (`d3d11va` / `dxva2` / `qsv` / `cuda` with automatic CPU fallback), and ultra-light `360p @ 0.5fps` `-preset ultrafast -crf 32` proxies.
   - Splits long clips (> 90s) into 25s segments to avoid transcoding huge multi-minute 4K files on slow CPUs.
   - For visual review, open the generated static `review.html` directly instead of keeping a background `serve` daemon running.
2. **Offline-only draft authoring (NO GUI automation)**:
   - Author the entire edit offline via `plan.json` + `scripts/build_from_plan.py` (milliseconds, minimal RAM).
   - **Do NOT launch `jianying_ui.py` / `cua-driver` / OCR screenshots** alongside JianYing Pro on low-spec machines.
   - Default social/web drafts to `1080x1920` (or `1920x1080`) at `30 fps` (~6.6x lighter render load than 4K 50fps).
   - Only import the screened head clips (`S`/`A`/needed top `B`) into the draft — never dump dozens of unscreened 4K raw files into JianYing.
3. **Smooth preview & export handoff**:
   - Recommend enabling JianYing's built-in **Proxy Mode (自动生成代理)** when previewing on the low-spec machine.
   - If local export is too slow or crashes due to low VRAM/RAM, pack only the used clips with `scripts/draft_tools.py pack-draft "<draft>" -o "<bundle>" --slim` (or sync via JianYing Cloud Draft) to render on a stronger GPU workstation or mobile/cloud host.
4. **Keep client footprint minimal**:
   - On low-spec PCs, only install Python 3.10+, FFmpeg, and `jianying-auto` (`GEMINI_API_KEY`); disable unrelated heavy MCP servers (`cua-driver`, `chrome-devtools`, `comfyui`, etc.).
