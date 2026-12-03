# Branch Reference: Windows 11 JianYing Pro Notes

Consult this file when running `jianying-auto` natively on Windows 10/11 or delegating rendering/UI automation to a Windows workstation over SSH.

## Paths & Environment

- **JianYing Pro executable**: `%LOCALAPPDATA%\JianyingPro\Apps\JianyingPro.exe` (override with `JIANYING_APP` env var).
- **Draft root**: `%LOCALAPPDATA%\JianyingPro\User Data\Projects\com.lveditor.draft` (override with `JIANYING_DRAFT_ROOT` env var).
- **cua-driver binary**: `%LOCALAPPDATA%\Programs\Cua\cua-driver\bin\cua-driver.exe` (installed via `irm https://cua.ai/driver/install.ps1 | iex`, override with `CUA_BIN`).
- **Python venv**: `<repo>\.venv\Scripts\python.exe` (installed via `install.ps1` with `pyJianYingDraft` + `uiautomation`).
- **Draft JSON format**:
  - JianYing Pro 5.x/6.x on Windows reads `draft_content.json` directly (plaintext).
  - JianYing Pro 11.9+ on Windows supports `draft_content.json` + `draft_info.json`; running `draft_tools.py sync-info` is safe on all versions and refuses to overwrite encrypted files.

## Verified Windows 11.9+ Runtime Mechanics

1. **Session 0 (SSH) vs Session 1 (Interactive Desktop)**:
   - OpenSSH sessions run in Session 0 where Win32 `EnumWindows` / `GetForegroundWindow()` sees 0 desktop windows.
   - `jianying_ui.py` automatically starts `cua-driver` via `cua-driver autostart kick` (Session 1) and launches `JianyingPro.exe` via `cua-driver call launch_app` so both run in the active interactive desktop (`SessionId = 1`).
2. **Focus-Guard Auto-Pause on Windows (Local & SSH)**:
   - On local interactive desktop (`GetForegroundWindow() != 0`), `Focus-Guard` reads the foreground window title and process image name via Win32 `GetWindowTextW` + `QueryFullProcessImageNameW` (~1ms, zero subprocess).
   - Inside SSH Session 0 (`GetForegroundWindow() == 0`), it falls back to `cua-driver list_windows` (`on_screen_only=True`) and takes the maximum `z_index` visible window in Session 1.
   - Matches any `JianyingPro.exe` process or window titled `剪映*` / `导出-*`. Once the user switches away from JianYing Pro, automation pauses immediately (exit code `2`, `reason: "user_left_foreground"`) and never yanks focus back.
3. **Qt6Quick UIA Strip + Built-in WinRT OCR Engine (Batch Multi-Select, Idempotent Toggles & Direct SpinBox Typing)**:
   - JianYing Pro 11.9+ on Windows uses `Qt6Quick` and strips internal UIA child nodes (exposing only 1–3 top-level QML shell windows, which also breaks legacy `pyJianYingDraft.JianyingController` UIA selectors).
   - When `observations` is empty on Windows, `jianying_ui.py` automatically falls back to `scripts/win_ocr.ps1` (Windows 11 built-in `Windows.Media.Ocr` `zh-Hans-CN`, ~400ms, zero external models, zero LLM tokens):
     - **Batch multi-select (`--clips` / `--exclude`)**: uses `Ctrl+A` for `--clips all` or `Ctrl+click` across matched timeline OCR items (all protected by Focus-Guard).
     - **Idempotent checkboxes (`--state on|off`, default `on`)**: maps `automation*` group names (or direct Chinese labels like `视频防抖` / `音频降噪` / `响度统一`) via `WIN_GROUP_LABELS`, samples cyan pixels immediately left of the OCR text (`-42..-2px`) to detect ON/OFF before clicking, and clicks `-18px` left of the label.
     - **Direct numeric input (`set-param`)**: locates the adjacent numeric OCR box (`0.0dB`, `0.1s`, `100%`, `1.0x`) on the same row as `--label` (or by `--slot`), double-clicks it, sends `Ctrl+A` → exact digits → `Return` (never steps `▲/▼` or drags sliders).
   - Shortcuts on Windows: `Shift+Z` (zoom-fit), `Ctrl+A` / `Ctrl+click` / `Shift+click` (multi-select), `Ctrl+Alt+C` / `Ctrl+Alt+V` (copy/paste attributes), `Ctrl+B` (split), `Ctrl+Z` (undo), `Ctrl+E` (export).
4. **Background Clicks vs Foreground Export**:
   - On Windows, `cua-driver` `delivery_mode="background"` penetrates occluding windows reliably for Home draft cards, timeline clips, top 13 resource tabs, audio library, and left menu (`菜单`).
   - Top-right borderless titlebar `导出` requires an unblocked foreground window (dismiss system topmost dialogs such as `Windows 安全中心` / UAC prompts on the Windows desktop before running `--allow-foreground export`).
5. **Legacy 5.x/6.x Export Fallback**:
   - On Windows JianYing 5.x/6.x where UIA controls are still exposed, `export --backend pyjianying` uses `pyJianYingDraft.JianyingController` directly without requiring `cua-driver`.

## Mac → Windows 11 (GPU) Render Handoff Pipeline

Author drafts offline on macOS (`0` UI interruption), then hand off heavy 4K NVENC rendering to a Windows 11 workstation (`RTX 3080 Ti` / discrete GPU):

1. **Option A — Shared NAS / SMB mount (`remap-paths`)**:
   ```bash
   python scripts/draft_tools.py remap-paths "我的草稿" \
     --map "/Volumes/NAS/Media=Z:\Media" \
     --map "/Users/me/Projects/assets=Z:\RenderAssets" \
     --target-os windows \
     --output "/Volumes/NAS/RenderQueue/我的草稿_win" --json
   ```
2. **Option B — Self-contained portable bundle (`pack-draft`)**:
   ```bash
   python scripts/draft_tools.py pack-draft "我的草稿" \
     -o "./portable/我的草稿" \
     --target-root "C:\Users\Administrator\AppData\Local\JianyingPro\User Data\Projects\com.lveditor.draft\我的草稿" \
     --target-os windows --slim --json
   ```
   Copy `./portable/我的草稿` to the Windows draft root (via `scp` / `rsync` / SMB), then run `draft_tools.py validate` and `jianying_ui.py --allow-foreground export --draft "我的草稿" --res 4k --fps 60` + `draft_tools.py qc-mp4` on Windows 11.
