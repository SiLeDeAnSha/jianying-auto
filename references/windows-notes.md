# Branch Reference: Windows 11 JianYing Pro Notes

Consult this file when running `jianying-auto` natively on Windows 10/11 or delegating rendering/UI automation to a Windows workstation over SSH.

## Paths & Environment

- **JianYing Pro executable**: `%LOCALAPPDATA%\JianyingPro\Apps\JianyingPro.exe` (override with `JIANYING_APP` env var).
- **Draft root**: `%LOCALAPPDATA%\JianyingPro\User Data\Projects\com.lveditor.draft` (override with `JIANYING_DRAFT_ROOT` env var).
- **Python venv**: `<repo>\.venv\Scripts\python.exe` (installed via `install.ps1` with `pyJianYingDraft` + `uiautomation`).
- **Draft JSON format**:
  - JianYing Pro 5.x/6.x on Windows reads `draft_content.json` directly (plaintext).
  - Newer JianYing Pro versions (e.g. 9.x–12.x) may also read/encrypt `draft_info.json`; running `draft_tools.py sync-info` is safe on both and refuses to overwrite encrypted files.

## UI Automation Backends on Windows

`scripts/jianying_ui.py` supports two backends on Windows:

1. **`cua-driver` (default, UIA + pixel fallback)**: Same 15 subcommands (`status`, `restart`, `open`, `export`, `stabilize`, `add-resource`, `toggle-panel`, `set-param`, `zoom-fit`, `seek`, `inspect-ui`, etc.), using `Ctrl` shortcuts, PowerShell clipboard (`Get-Clipboard` / `Set-Clipboard`), Win32 `SetForegroundWindow`, and `tasklist` / `taskkill`.
2. **`pyJianYingDraft.JianyingController` (`export --backend pyjianying`)**: Uses `uiautomation` directly to trigger export on JianYing Pro 5.x/6.x without requiring `cua-driver` (Windows-only).

## Remote Windows Workstation (Headless Mac + Win11 Render Node)

- Run GUI commands inside an **active desktop session** (`query user` shows `console` / `Active`; locked or disconnected RDP sessions pause desktop rendering).
- Keep the Windows machine unlocked (or with an active virtual/physical display) when invoking `jianying_ui.py` over SSH; your Mac stays 100% undisturbed while Windows executes UI clicks and GPU hardware encoding (NVENC).
- Before running UI commands on a freshly installed Windows JianYing version, run `python scripts/jianying_ui.py inspect-ui --region all` once to verify UIA automation labels match `references/ui-index.md`.
