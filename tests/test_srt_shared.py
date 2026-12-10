"""The shared SRT parser keeps the two established consumer text layouts."""
from __future__ import annotations

import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest


SCRIPTS = Path(__file__).resolve().parents[1] / "scripts"
sys.path.insert(0, str(SCRIPTS))
from subtitle_tools import parse_srt_text

SAMPLE = (
    "1\r\n00:00:00,250 --> 00:00:01.5\r\n  第一行  \r\n第二行\r\n \t \r\n"
    "00:00:02.05 --> 00:00:03,350\r\n第三行\r\n\r\n"
    "3\r\n00:00:05,000 --> 00:00:04,000\r\nSkip backwards cue\r\n\r\n"
    "4\r\nnot a timestamp\r\nSkip malformed cue\r\n"
)


class TestSharedSrtParser(unittest.TestCase):
    def test_one_parser_shares_timing_and_retains_consumer_layout(self):
        default = parse_srt_text(SAMPLE)
        preserved = parse_srt_text(SAMPLE, preserve_line_breaks=True)
        self.assertEqual(default, [
            {"text": "第一行 第二行", "start": .25, "duration": 1.25},
            {"text": "第三行", "start": 2.05, "duration": 1.3},
        ])
        self.assertEqual(preserved, [
            {"text": "第一行\n第二行", "start": .25, "duration": 1.25},
            default[1],
        ])

    def test_space_or_tab_separator_with_lf_or_crlf_does_not_merge_timed_cues(self):
        for ending in ("\n", "\r\n"):
            for blank in (" ", "\t", " \t "):
                with self.subTest(ending=repr(ending), blank=repr(blank)):
                    raw = ending.join(("1", "00:00:00.250 --> 00:00:01.000", "Un", blank,
                                       "2", "00:00:02.000 --> 00:00:03.000", "Deux"))
                    for preserve in (False, True):
                        self.assertEqual(parse_srt_text(raw, preserve_line_breaks=preserve), [
                            {"text": "Un", "start": .25, "duration": .75},
                            {"text": "Deux", "start": 2.0, "duration": 1.0},
                        ])

    def test_builder_and_proofreader_clis_keep_their_existing_join_rules(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            srt = root / "source.srt"
            srt.write_bytes(SAMPLE.encode("utf-8-sig"))
            cleaned = root / "cleaned.srt"
            cleaned_json = root / "cleaned.json"
            fix = subprocess.run(
                [sys.executable, "-B", str(SCRIPTS / "subtitle_tools.py"), "fix", str(srt),
                 "--output", str(cleaned), "--emit-json-segments", str(cleaned_json)],
                encoding="utf-8", capture_output=True, check=False,
            )
            self.assertEqual(fix.returncode, 0, fix.stdout or fix.stderr)
            output_segments = json.loads(cleaned_json.read_text(encoding="utf-8"))
            self.assertEqual(output_segments[0]["text"], "第一行 第二行")
            self.assertEqual(output_segments[0]["duration"], 1.25)

            draft_root = root / "drafts"
            explicit_name = "Legacy name without a revision prefix"
            payload = {"draft_name": explicit_name, "subtitles_srt": str(srt)}
            args = [sys.executable, "-B", str(SCRIPTS / "build_from_plan.py"),
                    "--plan", "-", "--root", str(draft_root)]
            for flags in (["--dry-run"], []):
                builder = subprocess.run(
                    [*args, *flags], input=json.dumps(payload), encoding="utf-8",
                    capture_output=True, check=False,
                )
                self.assertEqual(builder.returncode, 0, builder.stdout or builder.stderr)
                self.assertEqual(json.loads(builder.stdout)["draft_name"], explicit_name)
                if flags:
                    self.assertFalse(draft_root.exists())
            draft = json.loads((draft_root / explicit_name / "draft_content.json").read_text(encoding="utf-8"))
            self.assertEqual(
                [json.loads(material["content"])["text"] for material in draft["materials"]["texts"]],
                ["第一行\n第二行", "第三行"],
            )
            text_track = next(track for track in draft["tracks"] if track["type"] == "text")
            self.assertEqual(text_track["segments"][0]["target_timerange"], {"start": 250000, "duration": 1250000})
