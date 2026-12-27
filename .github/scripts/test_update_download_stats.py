#!/usr/bin/env python3
"""Unit tests for update_download_stats.py."""

from __future__ import annotations

import json
import sys
import tempfile
import unittest
import xml.etree.ElementTree as ET
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import update_download_stats as uds  # noqa: E402


def make_release(
    tag: str,
    assets: list[tuple[str, int]],
    *,
    draft: bool = False,
    prerelease: bool = False,
    published_at: str = "2026-11-03T07:31:40Z",
) -> dict:
    return {
        "tag_name": tag,
        "draft": draft,
        "prerelease": prerelease,
        "published_at": published_at,
        "assets": [{"name": name, "download_count": count} for name, count in assets],
    }


class TestUpdateDownloadStats(unittest.TestCase):
    def test_empty_release_list_refuses_to_overwrite(self) -> None:
        with self.assertRaises(ValueError):
            uds.summarize_releases([], repo="e-kotov/osrm-binaries")

    def test_prereleases_and_drafts_are_excluded(self) -> None:
        raw = [
            make_release("v26.11.0", [("osrm-v26.11.0-linux-x64-Release.tar.gz", 10), ("checksums.txt", 3)]),
            make_release("v26.12.0-rc.1", [("osrm-v26.12.0-rc.1-linux-x64-Release.tar.gz", 99)], prerelease=True),
            make_release("v26.12.0", [("osrm-v26.12.0-linux-x64-Release.tar.gz", 88)], draft=True),
        ]
        summary = uds.summarize_releases(raw, repo="e-kotov/osrm-binaries")
        self.assertEqual(summary["release_count"], 1)
        self.assertEqual(summary["total_binary_downloads"], 10)
        self.assertEqual(summary["total_checksum_downloads"], 3)
        self.assertEqual(summary["assets_by_tag"]["v26.11.0"]["checksums.txt"], 3)

    def test_unknown_asset_extension_fails(self) -> None:
        raw = [make_release("v26.12.0", [("osrm-v26.12.0-linux-x64-Release.tar.zst", 5)])]
        with self.assertRaises(ValueError):
            uds.summarize_releases(raw, repo="e-kotov/osrm-binaries")

    def test_decrease_refuses_unless_allowed(self) -> None:
        existing = [{"snapshot_at": "2026-12-20T02:17:00Z", "total_binary_downloads": 100}]
        lower = {"snapshot_at": "2026-12-27T02:17:00Z", "total_binary_downloads": 95}
        with self.assertRaises(ValueError):
            uds.merge_history(existing, lower, allow_decrease=False)
        merged = uds.merge_history(existing, lower, allow_decrease=True)
        self.assertEqual(len(merged), 2)

    def test_per_asset_decrease_hidden_by_higher_total_refuses(self) -> None:
        existing = [
            {
                "snapshot_at": "2026-12-20T02:17:00Z",
                "total_binary_downloads": 100,
                "assets_by_tag": {
                    "v26.11.0": {
                        "osrm-v26.11.0-linux-x64-Release.tar.gz": 60,
                        "osrm-v26.11.0-win32-x64-Release.tar.gz": 40,
                    }
                },
            }
        ]
        hidden_drop = {
            "snapshot_at": "2026-12-27T02:17:00Z",
            "total_binary_downloads": 110,
            "assets_by_tag": {
                "v26.11.0": {
                    "osrm-v26.11.0-linux-x64-Release.tar.gz": 75,
                    "osrm-v26.11.0-win32-x64-Release.tar.gz": 35,
                }
            },
        }
        with self.assertRaises(ValueError):
            uds.merge_history(existing, hidden_drop, allow_decrease=False)
        merged = uds.merge_history(existing, hidden_drop, allow_decrease=True)
        self.assertEqual(len(merged), 2)

    def test_same_day_rerun_replaces_instead_of_duplicating(self) -> None:
        existing = [
            {"snapshot_at": "2026-12-20T02:17:00Z", "total_binary_downloads": 100},
            {"snapshot_at": "2026-12-27T02:17:00Z", "total_binary_downloads": 120},
        ]
        rerun = {"snapshot_at": "2026-12-27T11:30:00Z", "total_binary_downloads": 125}
        merged = uds.merge_history(existing, rerun)
        self.assertEqual(len(merged), 2)
        self.assertEqual(merged[-1]["total_binary_downloads"], 125)

    def test_nice_axis_max_small_and_large_values(self) -> None:
        for val in [0, 1, 2, 3, 4, 5, 9, 10, 17, 99, 250, 2978, 199999]:
            axis_max, ticks = uds.nice_axis_max(val)
            self.assertGreaterEqual(axis_max, val)
            self.assertEqual(ticks[0], 0)
            self.assertEqual(ticks[-1], axis_max)

    def test_badge_formatting_boundaries(self) -> None:
        self.assertEqual(uds.format_badge_count(0), "0")
        self.assertEqual(uds.format_badge_count(4), "4")
        self.assertEqual(uds.format_badge_count(7895), "7,895")
        self.assertEqual(uds.format_badge_count(12345), "12.3k")
        self.assertEqual(uds.format_badge_count(999949), "999.9k")
        self.assertEqual(uds.format_badge_count(999950), "1.0M")

    def test_end_to_end_cli_writes_valid_badge_and_platform_charts(self) -> None:
        raw = [
            make_release(
                "v26.11.0",
                [
                    ("osrm-v26.11.0-linux-x64-Release.tar.gz", 3),
                    ("osrm-v26.11.0-win32-x64-Release.tar.gz", 1),
                    ("checksums.txt", 2),
                ],
            )
        ]
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            inp = tmp_path / "releases.json"
            out = tmp_path / "stats"
            inp.write_text(json.dumps(raw), encoding="utf-8")

            rc = uds.main(["--input-json", str(inp), "--out-dir", str(out)])
            self.assertEqual(rc, 0)

            for svg_name in (
                "downloads-badge.svg",
                "downloads-by-platform-light.svg",
                "downloads-by-platform-dark.svg",
            ):
                svg_text = (out / svg_name).read_text(encoding="utf-8")
                ET.fromstring(svg_text)

            self.assertIn(">4<", (out / "downloads-badge.svg").read_text(encoding="utf-8"))
            self.assertIn("includes automated CI runs", (out / "downloads-by-platform-light.svg").read_text(encoding="utf-8"))

            # Verify pinned immutable cutover baseline + same-day protection with injected clock
            hist_path = out / "history.jsonl"
            baseline = json.loads(hist_path.read_text(encoding="utf-8").splitlines()[0])
            pinned_ts = "2027-01-03T02:17:00Z"
            baseline["snapshot_at"] = pinned_ts
            hist_path.write_text(json.dumps(baseline) + "\n", encoding="utf-8")

            raw[0]["assets"][0]["download_count"] = 13  # +10 on linux-x64
            raw[0]["assets"][1]["download_count"] = 6   # +5 on win32-x64
            inp.write_text(json.dumps(raw), encoding="utf-8")

            cfg = tmp_path / "stats_config.json"
            cfg.write_text(
                json.dumps(
                    {
                        "badge_label": "downloads incl. CI",
                        "badge_mode": "post_cutover",
                        "cutover_snapshot": pinned_ts,
                        "post_cutover_label": "routine CI uses mirror",
                    }
                ),
                encoding="utf-8",
            )
            # Even a rerun on the SAME UTC date (2027-01-03) must NOT overwrite the pinned baseline!
            rc2 = uds.main(
                ["--input-json", str(inp), "--out-dir", str(out), "--config", str(cfg)],
                now=datetime(2027, 1, 3, 14, 0, 0, tzinfo=timezone.utc),
            )
            self.assertEqual(rc2, 0)
            self.assertEqual(len(hist_path.read_text(encoding="utf-8").splitlines()), 2)

            badge_after = (out / "downloads-badge.svg").read_text(encoding="utf-8")
            ET.fromstring(badge_after)
            self.assertIn("downloads since 2027-01-03", badge_after)
            self.assertIn(">15<", badge_after)

            chart_after = (out / "downloads-by-platform-light.svg").read_text(encoding="utf-8")
            ET.fromstring(chart_after)
            self.assertIn("+15 since 2027-01-03", chart_after)
            self.assertIn("routine CI uses mirror", chart_after)
            self.assertIn("Pre-2027-01-03 baseline (incl. CI)", chart_after)
            self.assertIn("+10", chart_after)
            self.assertIn("+5", chart_after)

    def test_out_of_order_history_and_invalid_config_rejected(self) -> None:
        existing = [{"snapshot_at": "2027-01-10T02:17:00Z", "total_binary_downloads": 100}]
        older = {"snapshot_at": "2027-01-03T02:17:00Z", "total_binary_downloads": 100}
        with self.assertRaises(ValueError):
            uds.merge_history(existing, older)

        # Already out-of-order existing history must be rejected even if new row is newer than last
        corrupt_existing = [
            {"snapshot_at": "2027-01-10T02:17:00Z", "total_binary_downloads": 100},
            {"snapshot_at": "2027-01-03T02:17:00Z", "total_binary_downloads": 100},
        ]
        newer = {"snapshot_at": "2027-01-17T02:17:00Z", "total_binary_downloads": 110}
        with self.assertRaises(ValueError):
            uds.merge_history(corrupt_existing, newer)

        # Exact duplicate of pinned timestamp must be rejected (neither overwritten nor appended)
        pinned = "2027-01-03T02:17:00Z"
        pinned_existing = [{"snapshot_at": pinned, "total_binary_downloads": 100}]
        dup_pinned = {"snapshot_at": pinned, "total_binary_downloads": 105}
        with self.assertRaises(ValueError):
            uds.merge_history(pinned_existing, dup_pinned, pinned_snapshot=pinned)

        # Invalid calendar/clock UTC timestamp must be rejected
        with self.assertRaises(ValueError):
            uds.parse_utc_timestamp("2027-02-30T25:99:99Z")

        with tempfile.TemporaryDirectory() as tmp:
            bad_cfg = Path(tmp) / "bad.json"
            bad_cfg.write_text(json.dumps({"badge_mode": "invalid"}), encoding="utf-8")
            with self.assertRaises(ValueError):
                uds.load_config(bad_cfg)
            bad_cfg.write_text(json.dumps({"cutover_snapshot": "2027-01-03"}), encoding="utf-8")
            with self.assertRaises(ValueError):
                uds.load_config(bad_cfg)
            bad_cfg.write_text(json.dumps({"cutover_snapshot": "2027-99-99T99:99:99Z"}), encoding="utf-8")
            with self.assertRaises(ValueError):
                uds.load_config(bad_cfg)
            # Obsolete cutover_date key must fail with a migration message
            bad_cfg.write_text(json.dumps({"cutover_date": "2027-01-03"}), encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "cutover_date.*cutover_snapshot"):
                uds.load_config(bad_cfg)
            # post_cutover without a pinned cutover_snapshot must fail
            bad_cfg.write_text(
                json.dumps({"badge_mode": "post_cutover", "cutover_snapshot": None}),
                encoding="utf-8",
            )
            with self.assertRaisesRegex(ValueError, "requires 'cutover_snapshot'"):
                uds.load_config(bad_cfg)

    def test_post_cutover_requires_already_recorded_unique_pin(self) -> None:
        raw = [
            make_release(
                "v26.11.0",
                [("osrm-v26.11.0-linux-x64-Release.tar.gz", 10)],
            )
        ]
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            inp = tmp_path / "releases.json"
            out = tmp_path / "stats"
            cfg = tmp_path / "stats_config.json"
            inp.write_text(json.dumps(raw), encoding="utf-8")
            # Pin matches `now` but is NOT already recorded in history.jsonl -> must fail
            pin = "2027-01-03T02:17:00Z"
            cfg.write_text(
                json.dumps({"badge_mode": "post_cutover", "cutover_snapshot": pin}),
                encoding="utf-8",
            )
            with self.assertRaisesRegex(ValueError, "not found in existing history.jsonl"):
                uds.main(
                    ["--input-json", str(inp), "--out-dir", str(out), "--config", str(cfg)],
                    now=datetime(2027, 1, 3, 2, 17, 0, tzinfo=timezone.utc),
                )

    def test_cli_cutover_override_still_protects_configured_pin(self) -> None:
        raw = [
            make_release(
                "v26.11.0",
                [("osrm-v26.11.0-linux-x64-Release.tar.gz", 30)],
            )
        ]
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            inp = tmp_path / "releases.json"
            out = tmp_path / "stats"
            out.mkdir(parents=True)
            cfg = tmp_path / "stats_config.json"
            inp.write_text(json.dumps(raw), encoding="utf-8")

            older_pin = "2027-01-03T02:17:00Z"
            configured_pin = "2027-01-10T02:17:00Z"
            history_rows = [
                {
                    "schema": 1,
                    "snapshot_at": older_pin,
                    "repo": "e-kotov/osrm-binaries",
                    "release_count": 1,
                    "total_binary_downloads": 10,
                    "total_checksum_downloads": 0,
                    "total_all_downloads": 10,
                    "platform_totals": {"linux-x64": 10},
                    "assets_by_tag": {"v26.11.0": {"osrm-v26.11.0-linux-x64-Release.tar.gz": 10}},
                },
                {
                    "schema": 1,
                    "snapshot_at": configured_pin,
                    "repo": "e-kotov/osrm-binaries",
                    "release_count": 1,
                    "total_binary_downloads": 20,
                    "total_checksum_downloads": 0,
                    "total_all_downloads": 20,
                    "platform_totals": {"linux-x64": 20},
                    "assets_by_tag": {"v26.11.0": {"osrm-v26.11.0-linux-x64-Release.tar.gz": 20}},
                },
            ]
            hist_path = out / "history.jsonl"
            hist_path.write_text(
                "".join(json.dumps(r) + "\n" for r in history_rows), encoding="utf-8"
            )
            cfg.write_text(
                json.dumps(
                    {
                        "badge_mode": "post_cutover",
                        "cutover_snapshot": configured_pin,
                    }
                ),
                encoding="utf-8",
            )

            rc = uds.main(
                [
                    "--input-json",
                    str(inp),
                    "--out-dir",
                    str(out),
                    "--config",
                    str(cfg),
                    "--cutover-snapshot",
                    older_pin,
                ],
                now=datetime(2027, 1, 10, 14, 0, 0, tzinfo=timezone.utc),
            )
            self.assertEqual(rc, 0)
            after_rows = [json.loads(line) for line in hist_path.read_text(encoding="utf-8").splitlines()]
            self.assertEqual(
                [r["snapshot_at"] for r in after_rows],
                [older_pin, configured_pin, "2027-01-10T14:00:00Z"],
            )


if __name__ == "__main__":
    unittest.main()
