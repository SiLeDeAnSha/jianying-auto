"""Shared local media/environment primitives. Callers own CLI and fallback policy."""
from __future__ import annotations

import ctypes
import json
import os
from pathlib import Path
import shutil
import subprocess
from typing import Any, Callable, Iterable, Sequence


def mac_jianying_binary_paths(name: str) -> tuple[str, ...]:
    return (
        f"/opt/homebrew/bin/{name}",
        f"/usr/local/bin/{name}",
        f"/Applications/VideoFusion-macOS.app/Contents/Resources/{name}",
    )


def find_path_binary(name: str, *, is_mac: bool = False, mac_fallbacks: Iterable[str] = ()) -> str | None:
    """PATH and optional explicit macOS fallbacks; no JianYing environment override."""
    found = shutil.which(name)
    if found:
        return found
    if is_mac:
        for candidate in mac_fallbacks:
            if Path(candidate).exists():
                return candidate
    return None


def find_jianying_binary(name: str, *, is_win: bool, is_mac: bool) -> str:
    """The historical media_tools/draft_tools resolution and error contract."""
    env_key = f"JIANYING_{name.upper()}"
    if os.environ.get(env_key) and Path(os.environ[env_key]).exists():
        return os.environ[env_key]
    found = shutil.which(name) or (shutil.which(f"{name}.exe") if is_win else None)
    if found:
        return found
    if is_mac:
        for candidate in mac_jianying_binary_paths(name):
            if Path(candidate).exists():
                return candidate
    elif is_win:
        local_app = os.environ.get("LOCALAPPDATA") or str(Path.home() / "AppData/Local")
        for candidate in (
            Path(local_app) / f"Microsoft/WinGet/Links/{name}.exe",
            Path(f"C:/ffmpeg/bin/{name}.exe"),
            Path(local_app) / f"JianyingPro/Apps/{name}.exe",
        ):
            if candidate.exists():
                return str(candidate)
    raise FileNotFoundError(f"{name} binary not found on PATH or standard install locations.")


def source_path(path: str | os.PathLike[str], *, expand_user: bool = True, strict: bool = False) -> Path:
    p = Path(path)
    return (p.expanduser() if expand_user else p).resolve(strict=strict)


def source_version(path: Path) -> tuple[str, int, int, int, int, int]:
    """Identify this exact local file version, including replace-in-place."""
    real = source_path(path, expand_user=False, strict=True)
    st = real.stat()
    return str(real), st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns, st.st_ctime_ns


def ffprobe_command(
    binary: str, path: Path, *, input_options: Sequence[str] = (),
    reports: Sequence[str] = ("-show_format", "-show_streams"),
    json_option: str = "-print_format", json_before_reports: bool = False,
) -> list[str]:
    """Build a probe argv without changing order, protocol constraints, or caller error policy."""
    output = (json_option, "json")
    options = (*output, *reports) if json_before_reports else (*reports, *output)
    return [binary, "-v", "error", *input_options, *options, str(path)]


def first_stream(
    streams: Iterable[dict[str, Any]], codec_type: str, *, exclude_attached_picture: bool = False
) -> dict[str, Any] | None:
    return next((s for s in streams if s.get("codec_type") == codec_type
                 and (not exclude_attached_picture or not s.get("disposition", {}).get("attached_pic"))), None)


def parse_probe_rate(rate_str: str | None) -> float:
    """Historical media_tools fps parsing (three digits; no stricter validation)."""
    if not rate_str or rate_str in ("0/0", "N/A"):
        return 0.0
    if "/" in rate_str:
        num, den = rate_str.split("/", 1)
        try:
            d = float(den)
            return round(float(num) / d, 3) if d else 0.0
        except ValueError:
            return 0.0
    try:
        return round(float(rate_str), 3)
    except ValueError:
        return 0.0


def probe_media_file(
    path: Path, ffprobe_bin: str, *,
    run: Callable[..., subprocess.CompletedProcess[str]] | None = None,
    parse_fps: Callable[[str | None], float] | None = None,
) -> dict[str, Any]:
    """Historical media_tools basic probe payload; hand larger policies back to consumers."""
    run_probe = subprocess.run if run is None else run
    fps_value = parse_probe_rate if parse_fps is None else parse_fps
    proc = run_probe(ffprobe_command(ffprobe_bin, path, json_before_reports=True), capture_output=True, text=True)
    if proc.returncode != 0:
        return {"path": str(path), "name": path.name, "ok": False, "error": proc.stderr.strip()}
    data = json.loads(proc.stdout or "{}")
    fmt = data.get("format") or {}
    streams = data.get("streams") or []
    v_stream = first_stream(streams, "video")
    a_stream = first_stream(streams, "audio")

    duration = 0.0
    for cand in (fmt.get("duration"), (v_stream or {}).get("duration"), (a_stream or {}).get("duration")):
        if cand not in (None, "N/A"):
            try:
                duration = round(float(cand), 3)
                break
            except ValueError:
                pass

    info: dict[str, Any] = {
        "path": str(path),
        "name": path.name,
        "ok": True,
        "size_bytes": path.stat().st_size if path.exists() else 0,
        "duration_sec": duration,
        "bit_rate_kbps": round(float(fmt.get("bit_rate", 0)) / 1000.0, 1) if fmt.get("bit_rate") else 0.0,
        "has_video": v_stream is not None,
        "has_audio": a_stream is not None,
    }
    if v_stream:
        fps = fps_value(v_stream.get("avg_frame_rate")) or fps_value(v_stream.get("r_frame_rate"))
        info.update(
            {
                "width": int(v_stream.get("width") or 0),
                "height": int(v_stream.get("height") or 0),
                "fps": fps,
                "video_codec": v_stream.get("codec_name"),
                "pix_fmt": v_stream.get("pix_fmt"),
            }
        )
    if a_stream:
        info.update(
            {
                "audio_codec": a_stream.get("codec_name"),
                "sample_rate": int(a_stream.get("sample_rate") or 0),
                "channels": int(a_stream.get("channels") or 0),
            }
        )
    return info


def probe_ffmpeg_hwaccels(
    binary: str | None, *, lowercase: bool = False,
    run: Callable[..., subprocess.CompletedProcess[str]] | None = None,
) -> list[str]:
    """Read advertised hwaccels; consumer owns cache and executable selection."""
    if not binary:
        return []
    run_probe = subprocess.run if run is None else run
    try:
        proc = run_probe([binary, "-hide_banner", "-hwaccels"], capture_output=True, text=True, timeout=4)
        if proc.returncode != 0:
            return []
        accels: list[str] = []
        started = False
        for line in proc.stdout.splitlines():
            entry = line.strip()
            if not entry:
                continue
            if entry.lower().startswith("hardware acceleration"):
                started = True
                continue
            if started:
                accels.append(entry.lower() if lowercase else entry)
        return accels
    except Exception:
        return []


def profile_path(explicit: str | None = None) -> Path:
    if explicit:
        return Path(explicit).expanduser()
    env_p = os.environ.get("JIANYING_AUTO_PROFILE_PATH")
    if env_p:
        return Path(env_p).expanduser()
    return Path.home() / ".jianying-auto/profile.json"


def detect_ram_gb(
    *, is_mac: bool, is_win: bool, check_output: Callable[..., str] | None = None,
) -> float | None:
    read = subprocess.check_output if check_output is None else check_output
    try:
        if is_mac:
            out = read(["sysctl", "-n", "hw.memsize"], text=True, timeout=3).strip()
            return round(int(out) / (1024 ** 3), 1)
        if is_win:
            class _MEMORYSTATUSEX(ctypes.Structure):
                _fields_ = [
                    ("dwLength", ctypes.c_ulong),
                    ("dwMemoryLoad", ctypes.c_ulong),
                    ("ullTotalPhys", ctypes.c_ulonglong),
                    ("ullAvailPhys", ctypes.c_ulonglong),
                    ("ullTotalPageFile", ctypes.c_ulonglong),
                    ("ullAvailPageFile", ctypes.c_ulonglong),
                    ("ullTotalVirtual", ctypes.c_ulonglong),
                    ("ullAvailVirtual", ctypes.c_ulonglong),
                    ("ullAvailExtendedVirtual", ctypes.c_ulonglong),
                ]

            st = _MEMORYSTATUSEX()
            st.dwLength = ctypes.sizeof(_MEMORYSTATUSEX)
            if ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(st)):
                return round(st.ullTotalPhys / (1024 ** 3), 1)
        meminfo = Path("/proc/meminfo")
        if meminfo.is_file():
            for line in meminfo.read_text(encoding="utf-8", errors="ignore").splitlines():
                if line.startswith("MemTotal:"):
                    kb = int(line.split()[1])
                    return round(kb / (1024 ** 2), 1)
    except Exception:
        pass
    return None


def detect_gpus(
    *, is_mac: bool, is_win: bool, run: Callable[..., subprocess.CompletedProcess[str]] | None = None,
    check_output: Callable[..., str] | None = None,
) -> tuple[list[str], bool]:
    execute = subprocess.run if run is None else run
    read = subprocess.check_output if check_output is None else check_output
    names: list[str] = []
    try:
        if is_mac:
            out = read(
                ["system_profiler", "SPDisplaysDataType"],
                text=True,
                stderr=subprocess.DEVNULL,
                timeout=6,
            )
            for line in out.splitlines():
                s = line.strip()
                if s.startswith("Chipset Model:"):
                    nm = s.split(":", 1)[1].strip()
                    if nm:
                        names.append(nm)
        elif is_win:
            proc = execute(
                [
                    "powershell",
                    "-NoProfile",
                    "-Command",
                    "(Get-CimInstance Win32_VideoController | Select-Object -ExpandProperty Name) -join \"`n\"",
                ],
                capture_output=True,
                text=True,
                timeout=6,
            )
            if proc.returncode == 0:
                names = [ln.strip() for ln in proc.stdout.splitlines() if ln.strip()]
    except Exception:
        pass

    discrete_tokens = ("rtx", "gtx", "geforce", "quadro", "radeon rx", "radeon pro", "arc a", "arc b", "nvidia", "titan")
    integrated_tokens = ("uhd", "intel hd", "iris", "microsoft basic", "virtual", "parsec", "vmware")
    has_discrete = False
    for nm in names:
        low = nm.lower()
        if any(tok in low for tok in discrete_tokens) and not any(tok in low for tok in integrated_tokens):
            has_discrete = True
            break
    return names, has_discrete


def recommend_profile(hw: dict[str, Any]) -> tuple[str, list[str]]:
    cores = int(hw.get("cpu_cores_logical") or 2)
    ram = hw.get("ram_gb")
    apple_silicon = bool(hw.get("apple_silicon"))
    discrete = bool(hw.get("has_discrete_gpu"))
    hwaccels = [str(x).lower() for x in (hw.get("ffmpeg_hwaccels") or [])]
    has_vt = apple_silicon and ("videotoolbox" in hwaccels or not hwaccels)
    reasons: list[str] = []

    if ram is not None and ram <= 10.0 and not has_vt:
        reasons.append(f"RAM {ram} GB (<= 10 GB, no Apple Silicon Media Engine)")
    if cores <= 4:
        reasons.append(f"CPU logical cores = {cores} (<= 4)")
    if not apple_silicon and not discrete and (ram is None or ram <= 16.0):
        reasons.append("No discrete GPU or Apple Silicon detected with <= 16 GB RAM")
    if reasons:
        return "lite", reasons

    if (ram is not None and ram >= 24.0) and cores >= 8 and (apple_silicon or discrete):
        accel_label = "Apple Silicon unified GPU" if apple_silicon else "Discrete GPU"
        return "performance", [f"RAM {ram} GB (>= 24 GB)", f"CPU {cores} cores (>= 8)", accel_label]

    std_reasons = [f"CPU {cores} cores"]
    if ram is not None:
        std_reasons.append(f"RAM {ram} GB")
    if has_vt:
        std_reasons.append("Apple Silicon + VideoToolbox hardware engine")
    elif discrete:
        std_reasons.append("Discrete GPU")
    else:
        std_reasons.append("Integrated GPU")
    return "standard", std_reasons
