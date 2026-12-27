#!/usr/bin/env python3
"""Fetch GitHub release download counts, append to history.jsonl, and render SVGs.

Zero external dependencies (Python 3 stdlib only). Designed to run weekly in
GitHub Actions and write outputs to an orphan `stats` branch.
"""

from __future__ import annotations

import argparse
import html
import http.client
import json
import math
import os
import re
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

PLATFORMS: tuple[tuple[str, str], ...] = (
    ("linux-x64", "Linux x64"),
    ("win32-x64", "Windows x64"),
    ("darwin-arm64", "macOS arm64"),
    ("linux-arm64", "Linux arm64"),
    ("darwin-x64", "macOS x64"),
    ("other", "Other"),
)
PLATFORM_KEYS = tuple(k for k, _ in PLATFORMS[:-1])

BINARY_SUFFIXES = (".tar.gz", ".tgz", ".zip", ".tar.xz", ".tar.bz2")
IGNORED_SUFFIXES = (".txt", ".sha256", ".sig", ".asc", ".json")

THEMES = {
    "light": {
        "bg": "#ffffff",
        "border": "#d0d7de",
        "title": "#1f2328",
        "subtitle": "#59636e",
        "label": "#1f2328",
        "axis": "#59636e",
        "grid": "#eaeef2",
        "bar_bg": "#f6f8fa",
        "baseline": "#afb8c1",
        "value": "#1f2328",
        "footer": "#656d76",
        "palette": {
            "linux-x64": "#0969da",
            "win32-x64": "#1a7f37",
            "darwin-arm64": "#8250df",
            "linux-arm64": "#bf8700",
            "darwin-x64": "#cf222e",
            "other": "#6e7781",
        },
    },
    "dark": {
        "bg": "#0d1117",
        "border": "#30363d",
        "title": "#e6edf3",
        "subtitle": "#8b949e",
        "label": "#e6edf3",
        "axis": "#8b949e",
        "grid": "#21262d",
        "bar_bg": "#161b22",
        "baseline": "#484f58",
        "value": "#e6edf3",
        "footer": "#8b949e",
        "palette": {
            "linux-x64": "#58a6ff",
            "win32-x64": "#3fb950",
            "darwin-arm64": "#bc8cff",
            "linux-arm64": "#d29922",
            "darwin-x64": "#f85149",
            "other": "#8b949e",
        },
    },
}


def semver_key(tag: str) -> tuple[tuple[int, ...], int, str]:
    """Sort stable semver tags above prereleases of the same base version."""
    core, sep, pre = tag.lstrip("vV").partition("-")
    nums = tuple(int(n) for n in re.findall(r"\d+", core)) or (0,)
    is_stable = 1 if not sep else 0
    return (nums, is_stable, pre)


def classify_asset(name: str) -> str:
    """Return 'binary', 'checksum', 'ignored', or 'unknown'."""
    lower = name.lower()
    if lower == "checksums.txt":
        return "checksum"
    if lower.endswith(BINARY_SUFFIXES):
        return "binary"
    if lower.endswith(IGNORED_SUFFIXES):
        return "ignored"
    return "unknown"


def classify_platform(name: str) -> str:
    lower = name.lower()
    for plat in PLATFORM_KEYS:
        if plat in lower:
            return plat
    return "other"


def fetch_releases(
    repo: str,
    token: str | None = None,
    max_retries: int = 3,
    backoff_seconds: float = 2.0,
) -> list[dict[str, Any]]:
    releases: list[dict[str, Any]] = []
    page = 1
    while True:
        url = f"https://api.github.com/repos/{repo}/releases?per_page=100&page={page}"
        headers = {
            "Accept": "application/vnd.github+json",
            "User-Agent": "osrm-binaries-download-stats",
            "X-GitHub-Api-Version": "2022-11-28",
        }
        if token:
            headers["Authorization"] = f"Bearer {token}"

        batch: list[dict[str, Any]] | None = None
        for attempt in range(1, max_retries + 1):
            req = urllib.request.Request(url, headers=headers)
            try:
                with urllib.request.urlopen(req, timeout=30) as resp:
                    batch = json.loads(resp.read().decode("utf-8"))
                break
            except urllib.error.HTTPError as exc:
                retryable = exc.code in (429, 500, 502, 503, 504)
                if not retryable or attempt == max_retries:
                    raise
                time.sleep(backoff_seconds * attempt)
            except (
                urllib.error.URLError,
                TimeoutError,
                ConnectionError,
                http.client.HTTPException,
            ):
                if attempt == max_retries:
                    raise
                time.sleep(backoff_seconds * attempt)

        if not batch:
            break
        releases.extend(batch)
        if len(batch) < 100:
            break
        page += 1
    return releases


def summarize_releases(
    raw_releases: list[dict[str, Any]],
    repo: str,
    now: datetime | None = None,
    strict_assets: bool = True,
) -> dict[str, Any]:
    if not raw_releases:
        raise ValueError("No releases returned from GitHub API; refusing to overwrite stats.")

    snapshot_dt = now or datetime.now(timezone.utc)
    snapshot_at = snapshot_dt.strftime("%Y-%m-%dT%H:%M:%SZ")

    platform_totals = {key: 0 for key, _ in PLATFORMS}
    total_binary = 0
    total_checksums = 0
    total_all = 0
    unknown_assets: list[str] = []
    raw_by_tag: dict[str, dict[str, int]] = {}
    release_rows: list[dict[str, Any]] = []

    for rel in raw_releases:
        if rel.get("draft") or rel.get("prerelease"):
            continue
        tag = str(rel["tag_name"])
        published_at = str(rel.get("published_at") or "")
        by_platform = {key: 0 for key, _ in PLATFORMS}
        bin_count = 0
        chk_count = 0
        all_count = 0
        asset_counts: dict[str, int] = {}

        for asset in rel.get("assets", []):
            name = str(asset.get("name", ""))
            dc = int(asset.get("download_count", 0))
            asset_counts[name] = dc
            all_count += dc
            kind = classify_asset(name)
            if kind == "binary":
                plat = classify_platform(name)
                by_platform[plat] += dc
                platform_totals[plat] += dc
                bin_count += dc
            elif kind == "checksum":
                chk_count += dc
            elif kind == "unknown":
                unknown_assets.append(f"{tag}/{name}")

        raw_by_tag[tag] = dict(sorted(asset_counts.items()))
        total_binary += bin_count
        total_checksums += chk_count
        total_all += all_count
        release_rows.append(
            {
                "tag": tag,
                "published_at": published_at,
                "binary_downloads": bin_count,
                "checksum_downloads": chk_count,
                "all_downloads": all_count,
                "platforms": by_platform,
            }
        )

    if not release_rows:
        raise ValueError("No published non-prerelease releases found; refusing to overwrite stats.")

    if unknown_assets and strict_assets:
        raise ValueError(
            "Unrecognized release asset(s) found (update BINARY_SUFFIXES or IGNORED_SUFFIXES): "
            + ", ".join(unknown_assets)
        )

    release_rows.sort(key=lambda r: semver_key(r["tag"]), reverse=True)
    ordered_raw_by_tag = {row["tag"]: raw_by_tag[row["tag"]] for row in release_rows}

    return {
        "schema": 1,
        "snapshot_at": snapshot_at,
        "repo": repo,
        "release_count": len(release_rows),
        "total_binary_downloads": total_binary,
        "total_checksum_downloads": total_checksums,
        "total_all_downloads": total_all,
        "platform_totals": platform_totals,
        "releases": release_rows,
        "assets_by_tag": ordered_raw_by_tag,
    }


def format_badge_count(n: int) -> str:
    if n >= 999_950:
        return f"{n / 1_000_000:.1f}M"
    if n >= 10_000:
        return f"{n / 1_000:.1f}k"
    return f"{n:,}"


def approx_text_width(text: str, font_size: float = 11.0) -> float:
    narrow = set("ilI1.,:;|!'` ")
    wide = set("mwMW@#%&")
    units = 0.0
    for ch in text:
        if ch in narrow:
            units += 0.36
        elif ch in wide:
            units += 0.86
        elif ch.isupper():
            units += 0.68
        else:
            units += 0.58
    return units * font_size


def nice_axis_max(max_val: int) -> tuple[int, list[int]]:
    if max_val <= 0:
        return 10, [0, 5, 10]
    raw_step = max(1.0, max_val / 5.0)
    mag = 10 ** int(math.floor(math.log10(raw_step)))
    norm = raw_step / mag
    if norm <= 1:
        step = int(1 * mag)
    elif norm <= 2:
        step = int(2 * mag)
    elif norm <= 2.5 and mag >= 10:
        step = int(2.5 * mag)
    elif norm <= 5:
        step = int(5 * mag)
    else:
        step = int(10 * mag)
    step = max(1, step)
    axis_max = int(math.ceil(max_val / step) * step)
    ticks = list(range(0, axis_max + 1, step))
    return axis_max, ticks


def largest_remainder_pcts(counts: list[int]) -> list[int]:
    total = sum(counts)
    if total <= 0:
        return [0 for _ in counts]
    raw = [c / total * 100.0 for c in counts]
    floored = [int(math.floor(p)) for p in raw]
    rem = 100 - sum(floored)
    order = sorted(range(len(raw)), key=lambda i: raw[i] - floored[i], reverse=True)
    for i in order[:rem]:
        floored[i] += 1
    return floored


def render_badge_svg(label: str, value: str, color: str = "#0969da") -> str:
    label_text_w = int(math.ceil(approx_text_width(label, 11.0)))
    value_text_w = int(math.ceil(approx_text_width(value, 11.0)))
    label_w = label_text_w + 14
    value_w = value_text_w + 14
    total_w = label_w + value_w
    esc_label = html.escape(label)
    esc_value = html.escape(value)
    label_cx = label_w / 2.0
    value_cx = label_w + value_w / 2.0
    return (
        f'<svg xmlns="http://www.w3.org/2000/svg" width="{total_w}" height="20" '
        f'viewBox="0 0 {total_w} 20" role="img" aria-label="{esc_label}: {esc_value}">\n'
        f"  <title>{esc_label}: {esc_value}</title>\n"
        f'  <linearGradient id="s" x2="0" y2="100%">\n'
        f'    <stop offset="0" stop-color="#bbb" stop-opacity=".1"/>\n'
        f'    <stop offset="1" stop-opacity=".1"/>\n'
        f"  </linearGradient>\n"
        f'  <clipPath id="r">\n'
        f'    <rect width="{total_w}" height="20" rx="3" fill="#fff"/>\n'
        f"  </clipPath>\n"
        f'  <g clip-path="url(#r)">\n'
        f'    <rect width="{label_w}" height="20" fill="#555"/>\n'
        f'    <rect x="{label_w}" width="{value_w}" height="20" fill="{color}"/>\n'
        f'    <rect width="{total_w}" height="20" fill="url(#s)"/>\n'
        f"  </g>\n"
        f'  <g fill="#fff" text-anchor="middle" '
        f'font-family="Verdana,Geneva,DejaVu Sans,sans-serif" '
        f'text-rendering="geometricPrecision" font-size="11">\n'
        f'    <text aria-hidden="true" x="{label_cx:.1f}" y="15" fill="#010101" '
        f'fill-opacity=".3" textLength="{label_text_w}" lengthAdjust="spacingAndGlyphs">{esc_label}</text>\n'
        f'    <text x="{label_cx:.1f}" y="14" textLength="{label_text_w}" lengthAdjust="spacingAndGlyphs">{esc_label}</text>\n'
        f'    <text aria-hidden="true" x="{value_cx:.1f}" y="15" fill="#010101" '
        f'fill-opacity=".3" textLength="{value_text_w}" lengthAdjust="spacingAndGlyphs">{esc_value}</text>\n'
        f'    <text x="{value_cx:.1f}" y="14" textLength="{value_text_w}" lengthAdjust="spacingAndGlyphs">{esc_value}</text>\n'
        f"  </g>\n"
        f"</svg>\n"
    )


def parse_utc_timestamp(value: Any, label: str = "timestamp") -> datetime:
    """Parse and validate a strict ISO-8601 UTC timestamp (YYYY-MM-DDTHH:MM:SSZ)."""
    if not isinstance(value, str) or not re.fullmatch(
        r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z", value
    ):
        raise ValueError(
            f"Invalid {label} (expected ISO-8601 UTC YYYY-MM-DDTHH:MM:SSZ): {value!r}"
        )
    try:
        return datetime.strptime(value, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
    except ValueError as exc:
        raise ValueError(f"Invalid calendar/clock {label}: {value!r}") from exc


def find_cutover_baseline(
    history: list[dict[str, Any]], cutover_snapshot: str | None
) -> dict[str, Any] | None:
    """Return the unique pinned immutable snapshot matching cutover_snapshot, if configured."""
    if not cutover_snapshot:
        return None
    parse_utc_timestamp(cutover_snapshot, label="cutover_snapshot")
    matches = [entry for entry in history if str(entry.get("snapshot_at", "")) == cutover_snapshot]
    if not matches:
        raise ValueError(
            f"Pinned cutover_snapshot {cutover_snapshot!r} was not found in existing history.jsonl."
        )
    if len(matches) > 1:
        raise ValueError(
            f"Pinned cutover_snapshot {cutover_snapshot!r} appears {len(matches)} times in history.jsonl; must be unique."
        )
    return matches[0]


def compute_post_cutover_deltas(
    summary: dict[str, Any], baseline_entry: dict[str, Any]
) -> tuple[dict[str, int], int]:
    """Compute per-platform post-cutover deltas and their exact sum (single definition)."""
    plat_totals = summary["platform_totals"]
    base_plats = baseline_entry.get("platform_totals") or {}
    deltas = {
        key: max(0, int(plat_totals.get(key, 0)) - int(base_plats.get(key, 0)))
        for key, _ in PLATFORMS
    }
    return deltas, sum(deltas.values())


def render_platform_chart_svg(
    summary: dict[str, Any],
    theme_name: str,
    baseline_entry: dict[str, Any] | None = None,
    post_cutover_label: str = "routine CI uses mirror",
    width: int = 720,
) -> str:
    t = THEMES[theme_name]
    total_bin = summary["total_binary_downloads"]
    plat_totals = summary["platform_totals"]
    updated_date = summary["snapshot_at"][:10]
    repo = summary["repo"]

    active = [(k, lbl) for k, lbl in PLATFORMS if plat_totals.get(k, 0) > 0]
    active.sort(key=lambda item: plat_totals[item[0]], reverse=True)
    int_pcts = largest_remainder_pcts([plat_totals[k] for k, _ in active])

    split_mode = baseline_entry is not None
    baseline_date = str(baseline_entry["snapshot_at"])[:10] if baseline_entry else ""
    base_plats = (baseline_entry.get("platform_totals") or {}) if baseline_entry else {}
    if baseline_entry is not None:
        post_totals, post_sum = compute_post_cutover_deltas(summary, baseline_entry)
    else:
        post_totals, post_sum = {k: 0 for k, _ in active}, 0

    pad_x = 24
    pad_top = 22
    header_h = 46
    legend_h = 24 if split_mode else 0
    row_h = 30
    bar_h = 18
    axis_h = 24
    footer_h = 22
    pad_bottom = 14

    label_col_w = 104
    if split_mode:
        val_strings = [f"+{post_totals[k]:,} ({plat_totals[k]:,} total)" for k, _ in active]
        value_col_w = max(148, int(math.ceil(max((approx_text_width(s, 11.5) for s in val_strings), default=0))) + 18)
    else:
        val_strings = [f"{plat_totals[k]:,} ({pct}%)" for (k, _), pct in zip(active, int_pcts)]
        value_col_w = max(96, int(math.ceil(max((approx_text_width(s, 12.0) for s in val_strings), default=0))) + 18)
    plot_x = pad_x + label_col_w
    plot_w = width - plot_x - pad_x - value_col_w
    plot_y = pad_top + header_h + legend_h + 6
    plot_h = len(active) * row_h
    height = plot_y + plot_h + axis_h + footer_h + pad_bottom

    max_val = max((plat_totals[k] for k, _ in active), default=0)
    axis_max, ticks = nice_axis_max(max_val)

    font = "-apple-system, BlinkMacSystemFont, 'Segoe UI', Helvetica, Arial, sans-serif"
    if split_mode:
        subtitle = (
            f"+{post_sum:,} since {baseline_date} ({post_cutover_label}) "
            f"· {total_bin:,} cumulative across {summary['release_count']} releases"
        )
    else:
        subtitle = (
            f"{total_bin:,} binary archives across {summary['release_count']} releases "
            f"· excludes checksums.txt · includes automated CI runs"
        )

    lines = [
        f'<svg xmlns="http://www.w3.org/2000/svg" width="{width}" height="{height}" '
        f'viewBox="0 0 {width} {height}" role="img" '
        f'aria-label="OSRM binary downloads by platform ({total_bin:,} total)">',
        f'  <rect x="0.5" y="0.5" width="{width - 1}" height="{height - 1}" rx="10" '
        f'fill="{t["bg"]}" stroke="{t["border"]}"/>',
        f'  <text x="{pad_x}" y="{pad_top + 16}" font-family="{font}" '
        f'font-size="16" font-weight="600" fill="{t["title"]}">OSRM Binary Downloads by Platform</text>',
        f'  <text x="{pad_x}" y="{pad_top + 35}" font-family="{font}" '
        f'font-size="12" fill="{t["subtitle"]}">{html.escape(subtitle)}</text>',
    ]

    if split_mode:
        leg_y = pad_top + header_h + 12
        leg1 = f"Pre-{baseline_date} baseline (incl. CI)"
        leg2 = f"Since {baseline_date} ({post_cutover_label})"
        x2 = pad_x + 16 + approx_text_width(leg1, 11.5) + 22
        lines.append(
            f'  <rect x="{pad_x}" y="{leg_y - 9}" width="10" height="10" rx="2" fill="{t["baseline"]}"/>'
        )
        lines.append(
            f'  <text x="{pad_x + 15}" y="{leg_y}" font-family="{font}" '
            f'font-size="11.5" fill="{t["subtitle"]}">{html.escape(leg1)}</text>'
        )
        lines.append(
            f'  <rect x="{x2:.1f}" y="{leg_y - 9}" width="10" height="10" rx="2" '
            f'fill="{t["palette"]["linux-x64"]}"/>'
        )
        lines.append(
            f'  <text x="{x2 + 15:.1f}" y="{leg_y}" font-family="{font}" '
            f'font-size="11.5" fill="{t["subtitle"]}">{html.escape(leg2)}</text>'
        )

    axis_y = plot_y + plot_h
    for tick in ticks:
        tx = plot_x + (tick / axis_max) * plot_w
        lines.append(
            f'  <line x1="{tx:.1f}" y1="{plot_y - 4}" x2="{tx:.1f}" y2="{axis_y + 2}" '
            f'stroke="{t["grid"]}" stroke-width="1"/>'
        )
        lines.append(
            f'  <text x="{tx:.1f}" y="{axis_y + 17}" text-anchor="middle" '
            f'font-family="{font}" font-size="11" fill="{t["axis"]}">{tick:,}</text>'
        )

    for idx, ((key, label), pct) in enumerate(zip(active, int_pcts)):
        by = plot_y + idx * row_h + (row_h - bar_h) / 2.0
        cnt = plat_totals[key]
        bar_w = (cnt / axis_max) * plot_w if axis_max else 0.0
        color = t["palette"][key]

        lines.append(
            f'  <rect x="{plot_x}" y="{by:.1f}" width="{plot_w}" height="{bar_h}" rx="4" '
            f'fill="{t["bar_bg"]}"/>'
        )
        lines.append(
            f'  <text x="{plot_x - 10}" y="{by + 13:.1f}" text-anchor="end" '
            f'font-family="{font}" font-size="12.5" font-weight="500" fill="{t["label"]}">'
            f'{html.escape(label)}</text>'
        )

        if bar_w > 0:
            if split_mode:
                base_cnt = min(cnt, int(base_plats.get(key, 0)))
                post_cnt = cnt - base_cnt
                base_w = (base_cnt / axis_max) * plot_w
                post_w = (post_cnt / axis_max) * plot_w
                clip_id = f"plat-clip-{idx}"
                lines.append(
                    f'  <defs><clipPath id="{clip_id}">'
                    f'<rect x="{plot_x}" y="{by:.1f}" width="{bar_w:.2f}" height="{bar_h}" rx="4"/>'
                    f"</clipPath></defs>"
                )
                lines.append(f'  <g clip-path="url(#{clip_id})">')
                if base_w > 0:
                    lines.append(
                        f'    <rect x="{plot_x}" y="{by:.1f}" width="{base_w + 0.4:.2f}" '
                        f'height="{bar_h}" fill="{t["baseline"]}"/>'
                    )
                if post_w > 0:
                    lines.append(
                        f'    <rect x="{plot_x + base_w:.2f}" y="{by:.1f}" '
                        f'width="{post_w + 0.4:.2f}" height="{bar_h}" fill="{color}"/>'
                    )
                lines.append("  </g>")
            else:
                lines.append(
                    f'  <rect x="{plot_x}" y="{by:.1f}" width="{bar_w:.2f}" height="{bar_h}" rx="4" '
                    f'fill="{color}"/>'
                )

        val_x = plot_x + bar_w + 10
        if split_mode:
            post_cnt = post_totals[key]
            lines.append(
                f'  <text x="{val_x:.1f}" y="{by + 13:.1f}" font-family="{font}" '
                f'font-size="11.5" fill="{t["value"]}">'
                f'<tspan font-weight="600" fill="{color}">+{post_cnt:,}</tspan>'
                f'<tspan fill="{t["subtitle"]}"> ({cnt:,} total)</tspan></text>'
            )
        else:
            lines.append(
                f'  <text x="{val_x:.1f}" y="{by + 13:.1f}" font-family="{font}" '
                f'font-size="12" fill="{t["value"]}">'
                f'<tspan font-weight="600">{cnt:,}</tspan>'
                f'<tspan fill="{t["subtitle"]}"> ({pct}%)</tspan></text>'
            )

    footer_y = height - pad_bottom
    footer_left = f"Source: GitHub Releases API ({repo}) · cumulative since publication"
    lines.append(
        f'  <text x="{pad_x}" y="{footer_y}" font-family="{font}" '
        f'font-size="10.5" fill="{t["footer"]}">{html.escape(footer_left)}</text>'
    )
    lines.append(
        f'  <text x="{width - pad_x}" y="{footer_y}" text-anchor="end" '
        f'font-family="{font}" font-size="10.5" fill="{t["footer"]}">Updated {updated_date} UTC</text>'
    )
    lines.append("</svg>\n")
    return "\n".join(lines)


def validate_history(entries: list[dict[str, Any]]) -> list[datetime]:
    """Validate every snapshot_at in history is a valid UTC timestamp in strictly increasing order."""
    parsed_dts: list[datetime] = []
    for idx, entry in enumerate(entries):
        ts = entry.get("snapshot_at")
        dt = parse_utc_timestamp(ts, label=f"history[{idx}].snapshot_at")
        if parsed_dts and dt <= parsed_dts[-1]:
            prev_ts = entries[idx - 1].get("snapshot_at")
            raise ValueError(
                f"Existing history.jsonl is out of order or contains duplicate timestamp "
                f"at index {idx} ({ts} <= {prev_ts}); refusing to modify history."
            )
        parsed_dts.append(dt)
    return parsed_dts


def load_history(path: Path) -> list[dict[str, Any]]:
    if not path.exists():
        return []
    entries: list[dict[str, Any]] = []
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if line:
            entries.append(json.loads(line))
    validate_history(entries)
    return entries


def build_history_entry(summary: dict[str, Any]) -> dict[str, Any]:
    return {
        "schema": summary["schema"],
        "snapshot_at": summary["snapshot_at"],
        "repo": summary["repo"],
        "release_count": summary["release_count"],
        "total_binary_downloads": summary["total_binary_downloads"],
        "total_checksum_downloads": summary["total_checksum_downloads"],
        "total_all_downloads": summary["total_all_downloads"],
        "platform_totals": summary["platform_totals"],
        "assets_by_tag": summary["assets_by_tag"],
    }


def merge_history(
    existing: list[dict[str, Any]],
    new_entry: dict[str, Any],
    allow_decrease: bool = False,
    pinned_snapshot: str | None = None,
    pinned_snapshots: set[str] | None = None,
) -> list[dict[str, Any]]:
    existing_dts = validate_history(existing)
    new_ts = new_entry.get("snapshot_at")
    new_dt = parse_utc_timestamp(new_ts, label="new_entry.snapshot_at")
    protected: set[str] = set()
    if pinned_snapshot is not None:
        protected.add(pinned_snapshot)
    if pinned_snapshots:
        protected.update(pinned_snapshots)
    for snap in protected:
        parse_utc_timestamp(snap, label="pinned_snapshot")
    new_day = str(new_ts)[:10]

    if existing:
        last = existing[-1]
        last_ts = str(last["snapshot_at"])
        last_dt = existing_dts[-1]
        if new_dt < last_dt:
            raise ValueError(
                f"Out-of-order snapshot timestamp ({new_ts} < {last_ts}); refusing to modify history."
            )
        if new_ts in protected:
            if any(str(e.get("snapshot_at")) == new_ts for e in existing):
                raise ValueError(
                    f"New snapshot timestamp ({new_ts}) duplicates pinned cutover_snapshot; "
                    "refusing to overwrite or duplicate pinned baseline."
                )
        if not allow_decrease:
            prev_total = int(last.get("total_binary_downloads", 0))
            curr_total = int(new_entry["total_binary_downloads"])
            if curr_total < prev_total:
                raise ValueError(
                    f"Total binary downloads fell ({prev_total} -> {curr_total}); "
                    "refusing to overwrite stats (pass --allow-decrease if assets were deleted)."
                )
            prev_assets_by_tag = last.get("assets_by_tag") or {}
            curr_assets_by_tag = new_entry.get("assets_by_tag") or {}
            drops: list[str] = []
            for tag, prev_assets in prev_assets_by_tag.items():
                curr_assets = curr_assets_by_tag.get(tag, {})
                for asset_name, prev_cnt in prev_assets.items():
                    curr_cnt = curr_assets.get(asset_name)
                    if curr_cnt is None:
                        drops.append(f"{tag}/{asset_name} ({prev_cnt} -> missing)")
                    elif int(curr_cnt) < int(prev_cnt):
                        drops.append(f"{tag}/{asset_name} ({prev_cnt} -> {curr_cnt})")
            if drops:
                sample = ", ".join(drops[:5])
                extra = f" (+{len(drops) - 5} more)" if len(drops) > 5 else ""
                raise ValueError(
                    f"Per-asset download count dropped: {sample}{extra}; "
                    "refusing to overwrite stats (pass --allow-decrease if assets were deleted)."
                )
        if last_ts[:10] == new_day and last_ts not in protected:
            return existing[:-1] + [new_entry]
        if new_dt <= last_dt:
            raise ValueError(
                f"Duplicate snapshot timestamp ({new_ts} <= {last_ts}); refusing to duplicate history row."
            )
    return existing + [new_entry]


def load_config(path: Path | None) -> dict[str, Any]:
    defaults: dict[str, Any] = {
        "badge_label": "downloads incl. CI",
        "badge_mode": "total",
        "cutover_snapshot": None,
        "post_cutover_badge_label": None,
        "post_cutover_label": "routine CI uses mirror",
    }
    if path and path.exists():
        loaded = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(loaded, dict):
            raise ValueError("stats_config.json must contain a JSON object.")
        if "cutover_date" in loaded:
            raise ValueError(
                "Obsolete config key 'cutover_date' is no longer supported; migrate to "
                "'cutover_snapshot' set to an exact recorded UTC timestamp (YYYY-MM-DDTHH:MM:SSZ)."
            )
        unknown_keys = sorted(set(loaded) - set(defaults))
        if unknown_keys:
            raise ValueError(f"Unknown config key(s) in stats_config.json: {', '.join(unknown_keys)}")
        defaults.update(loaded)
    if defaults["badge_mode"] not in ("total", "post_cutover"):
        raise ValueError(f"Invalid badge_mode in config: {defaults['badge_mode']!r}")
    snap = defaults["cutover_snapshot"]
    if snap is not None:
        parse_utc_timestamp(snap, label="cutover_snapshot")
    if defaults["badge_mode"] == "post_cutover" and not snap:
        raise ValueError(
            "badge_mode='post_cutover' requires 'cutover_snapshot' to be set to a recorded UTC timestamp."
        )
    return defaults


def main(argv: list[str] | None = None, now: datetime | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Update OSRM binary download history, SVG badge, and platform charts."
    )
    parser.add_argument("--repo", default="e-kotov/osrm-binaries", help="GitHub owner/repo")
    parser.add_argument("--input-json", type=Path, help="Read releases JSON from file instead of API")
    parser.add_argument("--out-dir", type=Path, required=True, help="Directory holding stats outputs")
    parser.add_argument("--config", type=Path, default=None, help="Optional stats_config.json path")
    parser.add_argument("--badge-label", default=None, help="Override badge label")
    parser.add_argument(
        "--cutover-snapshot",
        default=None,
        help="Override pinned cutover snapshot timestamp (YYYY-MM-DDTHH:MM:SSZ)",
    )
    parser.add_argument(
        "--allow-decrease",
        action="store_true",
        help="Allow asset download counts to decrease compared to the last snapshot",
    )
    args = parser.parse_args(argv)

    cfg = load_config(args.config)
    badge_label = args.badge_label or cfg["badge_label"]
    cutover_snapshot = args.cutover_snapshot or cfg["cutover_snapshot"]
    if cutover_snapshot is not None:
        parse_utc_timestamp(cutover_snapshot, label="--cutover-snapshot")
    badge_mode = cfg["badge_mode"]
    if badge_mode == "post_cutover" and not cutover_snapshot:
        raise ValueError(
            "badge_mode='post_cutover' requires a pinned cutover_snapshot."
        )
    post_cutover_badge_label = cfg.get("post_cutover_badge_label")
    post_cutover_label = cfg["post_cutover_label"]

    token = os.environ.get("GITHUB_TOKEN") or os.environ.get("GH_TOKEN") or None
    if args.input_json:
        raw_releases = json.loads(args.input_json.read_text(encoding="utf-8"))
    else:
        raw_releases = fetch_releases(args.repo, token=token)

    summary = summarize_releases(raw_releases, repo=args.repo, now=now)
    history_path = args.out_dir / "history.jsonl"
    existing_history = load_history(history_path)
    # Verify the pinned cutover snapshot is already recorded and unique BEFORE merging new_entry.
    baseline_entry = find_cutover_baseline(existing_history, cutover_snapshot)
    protected_snapshots = {s for s in (cfg["cutover_snapshot"], cutover_snapshot) if s}
    updated_history = merge_history(
        existing_history,
        build_history_entry(summary),
        allow_decrease=args.allow_decrease,
        pinned_snapshots=protected_snapshots,
    )

    # Render everything in memory before writing any file.
    if badge_mode == "post_cutover":
        assert baseline_entry is not None
        _, badge_count = compute_post_cutover_deltas(summary, baseline_entry)
        eff_badge_label = (
            args.badge_label
            or post_cutover_badge_label
            or f"downloads since {str(baseline_entry['snapshot_at'])[:10]}"
        )
    else:
        badge_count = summary["total_binary_downloads"]
        eff_badge_label = badge_label

    badge_svg = render_badge_svg(eff_badge_label, format_badge_count(badge_count), "#0969da")
    chart_light = render_platform_chart_svg(
        summary,
        "light",
        baseline_entry=baseline_entry,
        post_cutover_label=post_cutover_label,
    )
    chart_dark = render_platform_chart_svg(
        summary,
        "dark",
        baseline_entry=baseline_entry,
        post_cutover_label=post_cutover_label,
    )
    downloads_json = json.dumps(
        {k: v for k, v in summary.items() if k != "assets_by_tag"},
        indent=2,
    ) + "\n"
    history_text = "".join(
        json.dumps(entry, separators=(",", ":")) + "\n" for entry in updated_history
    )

    args.out_dir.mkdir(parents=True, exist_ok=True)
    (args.out_dir / "downloads-badge.svg").write_text(badge_svg, encoding="utf-8")
    (args.out_dir / "downloads-by-platform-light.svg").write_text(chart_light, encoding="utf-8")
    (args.out_dir / "downloads-by-platform-dark.svg").write_text(chart_dark, encoding="utf-8")
    (args.out_dir / "downloads.json").write_text(downloads_json, encoding="utf-8")
    history_path.write_text(history_text, encoding="utf-8")

    print(
        f"Updated stats for {args.repo}: {summary['total_binary_downloads']:,} binary downloads "
        f"across {summary['release_count']} releases ({len(updated_history)} snapshot(s) in history.jsonl)"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
