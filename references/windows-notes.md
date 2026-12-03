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
   - OpenSSH sessions run in Session 0 where Win32 `EnumWindows` sees 0 desktop windows.
   - `jianying_ui.py` automatically starts `cua-driver` via `cua-driver autostart kick` (Session 1) and launches `JianyingPro.exe` via `cua-driver call launch_app` so both run in the active interactive desktop (`SessionId = 1`).
2. **Qt6Quick UIA Strip + Built-in WinRT OCR Engine**:
   - JianYing Pro 11.9+ on Windows uses `Qt6Quick` and strips internal UIA child nodes (exposing only 1–3 top-level QML shell windows, which also breaks legacy `pyJianYingDraft.JianyingController` UIA selectors).
   - When `observations` is empty on Windows, `jianying_ui.py` automatically falls back to `scripts/win_ocr.ps1` (Windows 11 built-in `Windows.Media.Ocr` `zh-Hans-CN`, ~400ms, zero external models, zero LLM tokens) + cyan button pixel centroid detection.
3. **Background Clicks vs Foreground Export**:
   - On Windows, `cua-driver` `delivery_mode="background"` penetrates occluding windows reliably for Home draft cards, timeline clips, top 13 resource tabs, audio library, and left menu (`菜单`).
   - Top-right borderless titlebar `导出` requires an unblocked foreground window (dismiss system topmost dialogs such as `Windows 安全中心` / UAC prompts on the Windows desktop before running `--allow-foreground export`).
4. **Legacy 5.x/6.x Export Fallback**:
   - On Windows JianYing 5.x/6.x where UIA controls are still exposed, `export --backend pyjianying` uses `pyJianYingDraft.JianyingController` directly without requiring `cua-driver`.
