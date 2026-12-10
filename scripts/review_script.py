"""Export the spoken cuts in a plan or transcript without timeline metadata."""
from __future__ import annotations

import html
import json
from collections import defaultdict
from pathlib import Path
import re
from typing import Any, Iterable

if __package__:
    from .jy_core.fs_atomic import publish_new_file, staged_text
    from .subtitle_tools import parse_srt_text
else:
    from jy_core.fs_atomic import publish_new_file, staged_text
    from subtitle_tools import parse_srt_text


_UNNAMED = "未标注说话人"
_SPEECH_ROLES = {"caption", "captions", "subtitle", "subtitles", "dialogue", "speech", "interview_subtitle", "字幕", "口播"}
_NON_SPEECH_ROLES = {"title", "subtitle_title", "lower_third", "nameplate", "credit", "sfx", "music", "title_card"}
_NAME_ROLES = {"lower_third", "nameplate", "speaker_name", "名牌"}
_TECHNICAL = re.compile(
    r"^(?:sfx|bgm|music|sound effects?|ambience|silence|no speech|applause|laughter|"
    r"b[ -]?roll|cutaway|音乐|配乐|背景音乐|音效|环境音|静音|无声|无对白|掌声|笑|笑声|空镜|垫画)$",
    re.I,
)
_BRACKETED = re.compile(r"^(?:\[([^\[\]]+)\]|【([^【】]+)】|\(([^()]+)\)|（([^（）]+)）)\s*[：:]?\s*")
_VOICE_TAG = re.compile(r"^<v(?:\.[^ >]+)?\s+([^>]+)>\s*", re.I)
_COLON_SPEAKER = re.compile(r"^([\w·・.\- ]{1,32})[：:]\s*")
_PRESENTATION = re.compile(r"</?(?:b|i|u|s|font|span|v|c|ruby|rt)(?:\s[^<>]*|\.[^<> ]+)?\s*>", re.I)
_STYLE_TAG = re.compile(r"</?(?:b|i|u|s|font|span|c)(?:\s[^<>]*|\.[^<> ]+)?\s*>", re.I)
_ASS = re.compile(r"\{\\[^{}]+\}")
_TIME_LINE = re.compile(r"^\d{1,2}:\d{2}:\d{2}(?:[,.]\d{1,3})?\s*-->")
_SPK_FIELD = ("speaker", "speaker_name", "person")


def _string(value: Any) -> str:
    return value.strip() if isinstance(value, str) else ""


def _speaker_name(value: Any) -> str:
    name = " ".join(_string(value).split()).rstrip("：:").strip()
    if not name or _TECHNICAL.fullmatch(name):
        return ""
    return name


def _explicit_speaker(cue: dict) -> str:
    return next((name for key in _SPK_FIELD if (name := _speaker_name(cue.get(key)))), "")


def _role(segment: dict) -> str:
    return _string(segment.get("role") or segment.get("shot_role")).casefold().replace("-", "_")


def _join(left: str, right: str) -> str:
    # Do not inject punctuation. Keep the natural separator of ASCII words split into two cues.
    last, first = left[-1:], right[:1]
    space = (first.isascii() and first.isalnum()
             and ((last.isascii() and last.isalnum())
                  or (last and last in ".,;!?:" and left[-2:-1].isascii() and left[-2:-1].isalnum())))
    return left + (" " if space else "") + right


def _lines(raw: str, *, allow_colon: bool, known_names: set[str]) -> Iterable[tuple[str, str]]:
    for raw_line in raw.splitlines():
        line = _STYLE_TAG.sub("", _ASS.sub("", raw_line)).strip()
        if not line or _TIME_LINE.match(line):
            continue
        speaker = ""
        match = _VOICE_TAG.match(line) or _BRACKETED.match(line)
        if match:
            label = next(v for v in match.groups() if v is not None)
            if _TECHNICAL.fullmatch(label.strip()):
                continue
            # Parenthesized directions are not speakers; SRT name labels use []/【】/<v>.
            if not line.startswith(("(", "（")):
                speaker = _speaker_name(label)
                line = line[match.end():]
        else:
            match = _COLON_SPEAKER.match(line)
            if match:
                label = match[1].strip()
                if _TECHNICAL.fullmatch(label):
                    continue
                if allow_colon or label in known_names:
                    speaker = _speaker_name(label)
                    line = line[match.end():]
        line = " ".join(html.unescape(_PRESENTATION.sub("", line)).split())
        if speaker or line:
            yield speaker, line


def _is_caption(track: dict, seg: dict, selected: set[str], configured: set[str]) -> bool:
    role = _role(seg) or _role(track)
    if role in _NON_SPEECH_ROLES | _NAME_ROLES:
        return False
    name = _string(track.get("name")).casefold()
    if selected:
        return name in selected
    style = _string(seg.get("style")).casefold()
    return role in _SPEECH_ROLES or name in configured or any(
        token.startswith(("subtitle", "caption", "dialogue", "字幕", "口播"))
        for token in (name, style)
    )


def _plan_cues(plan: dict, path: Path, selected: set[str], speakers: dict[str, str]) -> Iterable[tuple[dict, str, str]]:
    if __package__:
        from .media_audits import is_interview_voice, iter_plan_segments, resolve_plan_media
    else:
        from media_audits import is_interview_voice, iter_plan_segments, resolve_plan_media

    cfg = plan.get("subtitle_rules") or {}
    configured = {_string(value).casefold() for value in cfg.get("apply_tracks", [])}
    tracks = list(plan.get("tracks") or [])
    imported_srt = None
    if raw_srt := plan.get("subtitles_srt"):
        srt = {"path": raw_srt} if isinstance(raw_srt, str) else raw_srt
        src = _string(srt["path"])
        srt_path = resolve_plan_media(plan, src)
        # Builder checks media_root/cwd; also accept an adjacent standalone plan and SRT.
        if not srt_path.exists() and not plan.get("media_root") and not Path(src).expanduser().is_absolute():
            srt_path = path.parent / (plan.get("media") or {}).get(src, src)
        cues = parse_srt_text(srt_path.read_text(encoding="utf-8-sig"), preserve_line_breaks=True)
        imported_srt = {"type": "text", "name": srt.get("track", "Subtitles"),
                        "role": "subtitle", "speaker": srt.get("speaker"), "segments": cues}
        tracks.append(imported_srt)

    raw_cards = plan.get("lower_third", [])
    cards = [raw_cards] if isinstance(raw_cards, dict) else raw_cards or []
    if cards:
        tracks.append({"type": "text", "role": "nameplate",
                       "segments": [{**card, "text": card.get("name")} for card in cards]})

    captions: list[tuple[Any, str, bool]] = []
    nameplates: list[tuple[int, int, str]] = []
    voice: list[tuple[Any, str, str, int]] = []
    for track in tracks:
        for item in iter_plan_segments({"tracks": [track]}):
            segment = item.segment
            who = _explicit_speaker(segment) or _explicit_speaker(track)
            if item.kind == "text":
                if _role(segment) in _NAME_ROLES or _role(track) in _NAME_ROLES or segment.get("style") == "name_main":
                    name = who or _speaker_name(segment.get("text"))
                    if name:
                        nameplates.append((item.start_us, item.end_us, name))
                elif _is_caption(track, segment, selected, configured):
                    captions.append((item, who, track is imported_srt))
            elif item.kind in ("video", "audio"):
                src = _string(segment.get("src"))
                source = str(resolve_plan_media(plan, src)) if src else ""
                who = who or speakers.get(src) or speakers.get(source) or ""
                interview = is_interview_voice(item) or segment.get("interview") is True or _role(segment) in {
                    "interview", "talking_head", "采访", "同期采访"}
                if who or interview:
                    priority = 3 if who else (2 if item.kind == "audio" else 1)
                    voice.append((item, source, who, priority))

    # Learn a legacy source name only from a non-conflicting authored ID, not the media filename.
    per_source: dict[str, set[str]] = defaultdict(set)
    for item, source, who, _ in voice:
        if source:
            if who:
                per_source[source].add(who)
            if item.kind == "video":
                per_source[source].update(name for left, right, name in nameplates
                                          if left < item.end_us and right > item.start_us)

    names = set(speakers.values()) | {name for _, _, name in nameplates}
    names.update(who for _, _, who, _ in voice if who)
    names.update(who for _, who, _ in captions if who)
    imported_speaker = ""
    for item, who, is_srt in sorted(captions, key=lambda pair: pair[0].start_us):
        source, inferred = _voice_at(item, voice, per_source)
        if not inferred:
            visible = {name for left, right, name in nameplates
                       if left <= (item.start_us + item.end_us) / 2 < right}
            if len(visible) == 1:
                inferred = visible.pop()
        current = who or inferred or (imported_speaker if is_srt and not source else "")
        # Colon in a native plan line can be ordinary prose such as “核心理念：……”.
        for marked, text in _lines(_string(item.segment.get("text")), allow_colon=is_srt and not bool(who),
                                    known_names=names):
            if marked:
                current = marked
                if is_srt:
                    imported_speaker = marked
            yield {"text": text, "start": item.start_us, "end": item.end_us}, current, source


def _voice_at(item: Any, voice: list[tuple[Any, str, str, int]],
              per_source: dict[str, set[str]]) -> tuple[str, str]:
    overlaps: dict[tuple[int, str, str], int] = defaultdict(int)
    for other, source, explicit, priority in voice:
        intersect = min(item.end_us, other.end_us) - max(item.start_us, other.start_us)
        if intersect <= 0:
            continue
        possible = per_source.get(source) or set()
        name = explicit or (next(iter(possible)) if len(possible) == 1 else "")
        # A known name unifies multiple camera/audio sources from the same speaker.
        key = (priority, "" if name else source, name)
        overlaps[key] += intersect
    if not overlaps:
        return "", ""
    ranked = sorted(overlaps.items(), key=lambda entry: (entry[0][0], entry[1]), reverse=True)
    (priority, src, name), overlap = ranked[0]
    if len(ranked) > 1 and ranked[1][0][0] == priority and ranked[1][1] == overlap:
        return "", ""
    return src, name


def _transcript_cues(data: Any) -> Iterable[tuple[dict, str, str]]:
    if isinstance(data, dict):
        data = next((data[key] for key in ("cues", "segments", "subtitles") if key in data), None)
    if not isinstance(data, list) or not all(isinstance(cue, dict) for cue in data):
        raise ValueError("Expected a plan or JSON cue array (or object with cues, segments, or subtitles).")
    # When times are supplied, use timeline order; otherwise preserve the authored cue order.
    if data and all(isinstance(cue.get("start"), (int, float)) for cue in data):
        data = sorted(data, key=lambda cue: cue["start"])
    current = ""
    for cue in data:
        if _role(cue) in _NON_SPEECH_ROLES | _NAME_ROLES:
            continue
        explicit = _explicit_speaker(cue)
        current = explicit or current
        for speaker, text in _lines(_string(cue.get("text")), allow_colon=not explicit,
                                    known_names={current}):
            current = speaker or current
            yield {**cue, "text": text}, current, ""


def export_script(path: Path, *, tracks: Iterable[str] = (), speaker_map: dict[str, str] | None = None,
                  default_speaker: str = "") -> tuple[str, dict[str, int]]:
    default_speaker = _speaker_name(default_speaker)
    raw = path.read_text(encoding="utf-8-sig")
    if path.suffix.casefold() == ".srt":
        data = parse_srt_text(raw, preserve_line_breaks=True)
    elif path.suffix.casefold() == ".json":
        data = json.loads(raw)
    else:
        raise ValueError("Use a plan/marked cue JSON file or an SRT file with speaker labels.")
    selected = {_string(track).casefold() for track in tracks}
    is_plan = isinstance(data, dict) and ("tracks" in data or "subtitles_srt" in data)
    speakers = {str(key): name for key, value in (speaker_map or {}).items() if (name := _speaker_name(value))}
    cues = _plan_cues(data, path, selected, speakers) if is_plan else _transcript_cues(data)
    blocks: list[tuple[tuple[str, str], str]] = []
    seen: set[tuple] = set()
    count = unnamed = 0
    for cue, who, source in cues:
        text = cue["text"]
        if not text:
            continue
        display = who or default_speaker or _UNNAMED
        key = (display, source if not who and not default_speaker else "")
        if is_plan:
            fingerprint = (*key, cue["start"], cue["end"], text)
            if fingerprint in seen:
                continue
            seen.add(fingerprint)
        count += 1
        unnamed += not who and not default_speaker
        if blocks and blocks[-1][0] == key:
            blocks[-1] = (key, _join(blocks[-1][1], text))
        else:
            blocks.append((key, text))
    if not blocks:
        raise ValueError("No spoken subtitle cues found. Mark caption tracks/segments or pass --track NAME.")
    output = "\n\n".join(f"{key[0]}：\n{text}" for key, text in blocks) + "\n"
    return output, {"cue_count": count, "speaker_blocks": len(blocks), "unlabeled_cues": unnamed}


def cmd_export_script(args) -> int:
    speakers = None
    if args.speaker_map:
        speakers = json.loads(Path(args.speaker_map).expanduser().read_text(encoding="utf-8-sig"))
        if not isinstance(speakers, dict) or not all(_speaker_name(value) for value in speakers.values()):
            raise ValueError("--speaker-map must be a JSON object mapping source aliases/paths to displayed names.")
    document, counts = export_script(Path(args.input).expanduser().resolve(), tracks=args.track,
                                     speaker_map=speakers, default_speaker=args.default_speaker)
    if not args.output:
        print(document, end="")
        return 0
    output = Path(args.output).expanduser().absolute()
    if output.suffix.casefold() not in (".md", ".txt"):
        raise ValueError("--output must end in .md or .txt")
    output.parent.mkdir(parents=True, exist_ok=True)
    with staged_text(output, document, newline="\n") as staged:
        try:
            publish_new_file(staged, output)
        except FileExistsError as exc:
            raise FileExistsError(f"Review script already exists; refusing to overwrite: {output}") from exc
    print(json.dumps({"ok": True, "output": str(output), **counts}, ensure_ascii=False, indent=2))
    return 0
