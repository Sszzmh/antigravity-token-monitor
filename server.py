import argparse
import glob
import json
import os
import re
import sys
import time
from collections import defaultdict
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from mcp.server.fastmcp import FastMCP

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8")
if hasattr(sys.stderr, "reconfigure"):
    sys.stderr.reconfigure(encoding="utf-8")

PLUGIN_ROOT = Path(__file__).resolve().parent
UI_HTML_PATH = PLUGIN_ROOT / "ui.html"
APP_URI = "ui://token-monitor/dashboard.html"
DEFAULT_BRAIN_DIR = Path.home() / ".gemini" / "antigravity" / "brain"

MODEL_PRICING: list[tuple[str, tuple[float, float, float]]] = [
    ("claude-opus", (15.0, 1.5, 75.0)),
    ("claude-sonnet", (3.0, 0.3, 15.0)),
    ("claude-haiku", (0.8, 0.08, 4.0)),
    ("neon", (2.5, 0.25, 15.0)),
    ("carbon", (2.0, 0.20, 12.0)),
    ("hydrogen", (0.35, 0.035, 1.5)),
    ("helium", (1.25, 0.125, 10.0)),
]
DEFAULT_PRICING = (1.5, 0.15, 8.0)


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Antigravity Token Monitor MCP App")
    parser.add_argument("--data-dir", default=str(PLUGIN_ROOT / ".data"))
    parser.add_argument("--brain-dir", default=str(DEFAULT_BRAIN_DIR))
    args, _ = parser.parse_known_args()
    return args


ARGS = parse_args()
DATA_DIR = Path(ARGS.data_dir)
BRAIN_DIR = Path(ARGS.brain_dir)
DATA_DIR.mkdir(parents=True, exist_ok=True)
CACHE_FILE = DATA_DIR / "transcript_cache_v1.json"


def estimate_cost(model: str, inp: int, cache_read: int, out: int) -> float:
    m = (model or "").lower()
    in_p, cache_p, out_p = DEFAULT_PRICING
    for key, prices in MODEL_PRICING:
        if key in m:
            in_p, cache_p, out_p = prices
            break
    return (inp * in_p + cache_read * cache_p + out * out_p) / 1_000_000.0


def estimate_cache_savings(model: str, cache_read: int) -> float:
    if cache_read <= 0:
        return 0.0
    m = (model or "").lower()
    in_p, cache_p, _ = DEFAULT_PRICING
    for key, prices in MODEL_PRICING:
        if key in m:
            in_p, cache_p, _ = prices
            break
    return (cache_read * max(0.0, in_p - cache_p)) / 1_000_000.0


def format_model_name(raw: str) -> str:
    if not raw:
        return "Unknown"
    parts = raw.replace("_", "-").split("-")
    pretty = []
    for p in parts:
        if p.lower() in (
            "gemini", "claude", "opus", "sonnet", "haiku",
            "neon", "carbon", "hydrogen", "helium",
            "high", "medium", "low", "xhigh", "tiered",
        ):
            pretty.append(p.capitalize())
        else:
            pretty.append(p)
    return " ".join(pretty)


def extract_title_from_user_input(content: str) -> str:
    if not content:
        return ""
    m = re.search(r"<USER_REQUEST>\s*(.*?)\s*</USER_REQUEST>", content, re.DOTALL)
    text = m.group(1) if m else content
    text = re.sub(r"\s+", " ", text).strip()
    if len(text) > 72:
        text = text[:71] + "…"
    return text


def parse_iso_ts(ts: str) -> float:
    if not ts:
        return 0.0
    try:
        if ts.endswith("Z"):
            ts = ts[:-1] + "+00:00"
        return datetime.fromisoformat(ts).timestamp()
    except Exception:
        return 0.0


class IncrementalTranscriptStore:
    """Reads Antigravity transcript.jsonl files incrementally with byte-offset caching."""

    def __init__(self, brain_dir: Path, cache_file: Path):
        self.brain_dir = brain_dir
        self.cache_file = cache_file
        self.files: dict[str, dict[str, Any]] = {}
        self._load_disk_cache()

    def _load_disk_cache(self) -> None:
        if not self.cache_file.exists():
            return
        try:
            data = json.loads(self.cache_file.read_text(encoding="utf-8"))
            if isinstance(data, dict) and data.get("version") == 1:
                self.files = data.get("files", {})
        except Exception:
            self.files = {}

    def _save_disk_cache(self) -> None:
        try:
            tmp = self.cache_file.with_suffix(".tmp")
            payload = {"version": 1, "updated_at": time.time(), "files": self.files}
            tmp.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
            tmp.replace(self.cache_file)
        except Exception:
            pass

    def sync(self) -> int:
        pattern = str(self.brain_dir / "*" / ".system_generated" / "logs" / "transcript.jsonl")
        paths = glob.glob(pattern)
        dirty = False
        seen = set()

        for p in paths:
            seen.add(p)
            try:
                st = os.stat(p)
            except OSError:
                continue

            conv_id = Path(p).parents[2].name
            entry = self.files.get(p)
            if entry and entry.get("size") == st.st_size and entry.get("mtime") == st.st_mtime:
                continue

            if not entry or st.st_size < entry.get("offset", 0):
                entry = {
                    "conv_id": conv_id,
                    "title": "",
                    "offset": 0,
                    "size": 0,
                    "mtime": 0.0,
                    "events": [],
                }

            offset = entry["offset"]
            try:
                with open(p, "rb") as fh:
                    fh.seek(offset)
                    chunk = fh.read()
            except OSError:
                continue

            last_nl = chunk.rfind(b"\n")
            if last_nl == -1:
                continue
            processable = chunk[: last_nl + 1]
            actual_offset = offset + len(processable)

            for raw_line in processable.splitlines():
                if not raw_line.strip():
                    continue
                try:
                    obj = json.loads(raw_line.decode("utf-8", errors="replace"))
                except Exception:
                    continue

                if not entry["title"] and obj.get("type") == "USER_INPUT":
                    t = extract_title_from_user_input(str(obj.get("content") or ""))
                    if t:
                        entry["title"] = t

                if "input_tokens" in obj or "output_tokens" in obj or "cache_read_tokens" in obj:
                    inp = int(obj.get("input_tokens") or 0)
                    cache_r = int(obj.get("cache_read_tokens") or 0)
                    out = int(obj.get("output_tokens") or 0)
                    if inp == 0 and cache_r == 0 and out == 0:
                        continue
                    ts = parse_iso_ts(str(obj.get("created_at") or ""))
                    if ts <= 0:
                        ts = st.st_mtime
                    entry["events"].append([
                        round(ts, 1),
                        str(obj.get("model") or "unknown"),
                        inp,
                        cache_r,
                        out,
                    ])

            entry["offset"] = actual_offset
            entry["size"] = st.st_size
            entry["mtime"] = st.st_mtime
            self.files[p] = entry
            dirty = True

        for k in [k for k in list(self.files.keys()) if k not in seen]:
            del self.files[k]
            dirty = True

        if dirty:
            self._save_disk_cache()

        return len(paths)

    def build_report(
        self,
        range_key: str = "7d",
        sort_by: str = "recent",
        selected_date: str | None = None,
    ) -> dict[str, Any]:
        t0 = time.perf_counter()
        total_files = self.sync()

        now = time.time()
        local_tz = datetime.now().astimezone().tzinfo or timezone.utc
        now_dt = datetime.fromtimestamp(now, tz=local_tz)
        today_date = now_dt.date()

        range_seconds_map = {
            "5h": 5 * 3600,
            "24h": 24 * 3600,
            "7d": 7 * 86400,
            "30d": 30 * 86400,
            "all": None,
        }
        range_key = (range_key or "7d").lower()
        if range_key not in range_seconds_map:
            range_key = "7d"

        if selected_date and not re.match(r"^\d{4}-\d{2}-\d{2}$", selected_date):
            selected_date = None

        cutoff = (now - range_seconds_map[range_key]) if range_seconds_map[range_key] else 0.0
        cutoff_5h = now - 5 * 3600
        cutoff_7d = now - 7 * 86400

        win_5h = {"input": 0, "cache": 0, "output": 0, "turns": 0, "cost": 0.0, "oldest_ts": None}
        win_7d = {"input": 0, "cache": 0, "output": 0, "turns": 0, "cost": 0.0, "oldest_ts": None}

        daily_map: dict[str, dict[str, Any]] = defaultdict(
            lambda: {
                "input": 0,
                "cache": 0,
                "output": 0,
                "turns": 0,
                "cost": 0.0,
                "sessions": set(),
                "models": defaultdict(int),
            }
        )

        kpi = {"input": 0, "cache": 0, "output": 0, "turns": 0, "cost": 0.0, "saved": 0.0}
        models_agg: dict[str, dict[str, Any]] = {}
        sessions_list: list[dict[str, Any]] = []
        buckets: dict[str, dict[str, int]] = defaultdict(
            lambda: {"input": 0, "cache": 0, "output": 0, "turns": 0}
        )
        hourly_all = [0] * 24
        hourly_turns = [0] * 24
        all_turns_total = 0
        all_tokens_total = 0
        all_saved_total = 0.0

        hourly_mode = bool(selected_date) or (range_key in ("5h", "24h"))

        for entry in self.files.values():
            conv_id = entry["conv_id"]
            title = entry.get("title") or f"Session {conv_id[:8]}"
            sess_in = sess_cache = sess_out = sess_turns = 0
            sess_cost = 0.0
            sess_last_ts = 0.0
            sess_models: dict[str, int] = defaultdict(int)

            for ev in entry.get("events", []):
                ts, model, inp, cache_r, out = ev
                cost = estimate_cost(model, inp, cache_r, out)
                saved = estimate_cache_savings(model, cache_r)
                dt = datetime.fromtimestamp(ts, tz=local_tz)
                d_str = dt.strftime("%Y-%m-%d")

                ev_total = inp + cache_r + out
                hourly_all[dt.hour] += ev_total
                hourly_turns[dt.hour] += 1
                all_turns_total += 1
                all_tokens_total += ev_total
                all_saved_total += saved

                d_rec = daily_map[d_str]
                d_rec["input"] += inp
                d_rec["cache"] += cache_r
                d_rec["output"] += out
                d_rec["turns"] += 1
                d_rec["cost"] += cost
                d_rec["sessions"].add(conv_id)
                d_rec["models"][model] += ev_total

                if ts >= cutoff_5h:
                    win_5h["input"] += inp
                    win_5h["cache"] += cache_r
                    win_5h["output"] += out
                    win_5h["turns"] += 1
                    win_5h["cost"] += cost
                    if win_5h["oldest_ts"] is None or ts < win_5h["oldest_ts"]:
                        win_5h["oldest_ts"] = ts

                if ts >= cutoff_7d:
                    win_7d["input"] += inp
                    win_7d["cache"] += cache_r
                    win_7d["output"] += out
                    win_7d["turns"] += 1
                    win_7d["cost"] += cost
                    if win_7d["oldest_ts"] is None or ts < win_7d["oldest_ts"]:
                        win_7d["oldest_ts"] = ts

                if selected_date:
                    if d_str != selected_date:
                        continue
                else:
                    if ts < cutoff:
                        continue

                kpi["input"] += inp
                kpi["cache"] += cache_r
                kpi["output"] += out
                kpi["turns"] += 1
                kpi["cost"] += cost
                kpi["saved"] += saved

                m_agg = models_agg.get(model)
                if not m_agg:
                    m_agg = {
                        "id": model,
                        "label": format_model_name(model),
                        "input": 0,
                        "cache": 0,
                        "output": 0,
                        "turns": 0,
                        "cost": 0.0,
                    }
                    models_agg[model] = m_agg
                m_agg["input"] += inp
                m_agg["cache"] += cache_r
                m_agg["output"] += out
                m_agg["turns"] += 1
                m_agg["cost"] += cost

                b_key = dt.strftime("%Y-%m-%d %H:00") if hourly_mode else d_str
                buckets[b_key]["input"] += inp
                buckets[b_key]["cache"] += cache_r
                buckets[b_key]["output"] += out
                buckets[b_key]["turns"] += 1

                sess_in += inp
                sess_cache += cache_r
                sess_out += out
                sess_turns += 1
                sess_cost += cost
                if ts > sess_last_ts:
                    sess_last_ts = ts
                sess_models[model] += inp + cache_r + out

            if sess_turns > 0:
                top_model = max(sess_models.items(), key=lambda x: x[1])[0]
                denom = sess_in + sess_cache
                sessions_list.append({
                    "id": conv_id,
                    "short_id": conv_id[:8],
                    "title": title,
                    "model": format_model_name(top_model),
                    "raw_model": top_model,
                    "input": sess_in,
                    "cache": sess_cache,
                    "output": sess_out,
                    "total": sess_in + sess_cache + sess_out,
                    "turns": sess_turns,
                    "cache_hit_pct": round((sess_cache / denom) * 100, 1) if denom > 0 else 0.0,
                    "cost": round(sess_cost, 4),
                    "last_ts": sess_last_ts,
                    "last_time": datetime.fromtimestamp(sess_last_ts, tz=local_tz).strftime("%m-%d %H:%M"),
                })

        # Build timeline buckets
        timeline: list[dict[str, Any]] = []
        if selected_date:
            for h in range(24):
                k = f"{selected_date} {h:02d}:00"
                v = buckets.get(k, {"input": 0, "cache": 0, "output": 0, "turns": 0})
                timeline.append({"key": k, "label": f"{h:02d}:00", **v})
        elif range_key == "5h":
            for i in range(5, -1, -1):
                dt = now_dt - timedelta(hours=i)
                k = dt.strftime("%Y-%m-%d %H:00")
                v = buckets.get(k, {"input": 0, "cache": 0, "output": 0, "turns": 0})
                timeline.append({"key": k, "label": dt.strftime("%H:00"), **v})
        elif range_key == "24h":
            for i in range(23, -1, -1):
                dt = now_dt - timedelta(hours=i)
                k = dt.strftime("%Y-%m-%d %H:00")
                v = buckets.get(k, {"input": 0, "cache": 0, "output": 0, "turns": 0})
                timeline.append({"key": k, "label": dt.strftime("%H:00"), **v})
        elif range_key == "7d":
            for i in range(6, -1, -1):
                dt = now_dt - timedelta(days=i)
                k = dt.strftime("%Y-%m-%d")
                v = buckets.get(k, {"input": 0, "cache": 0, "output": 0, "turns": 0})
                timeline.append({"key": k, "label": dt.strftime("%m-%d"), **v})
        elif range_key == "30d":
            for i in range(29, -1, -1):
                dt = now_dt - timedelta(days=i)
                k = dt.strftime("%Y-%m-%d")
                v = buckets.get(k, {"input": 0, "cache": 0, "output": 0, "turns": 0})
                timeline.append({"key": k, "label": dt.strftime("%m-%d"), **v})
        else:
            for k in sorted(buckets.keys()):
                v = buckets[k]
                timeline.append({"key": k, "label": k[5:], **v})

        # Build 12-week calendar heatmap
        monday_this_week = today_date - timedelta(days=today_date.weekday())
        start_date = monday_this_week - timedelta(weeks=11)
        end_date = monday_this_week + timedelta(days=6)

        non_zero_totals = []
        cur = start_date
        while cur <= end_date:
            d_str = cur.strftime("%Y-%m-%d")
            if d_str in daily_map:
                r = daily_map[d_str]
                tot = r["input"] + r["cache"] + r["output"]
                if tot > 0:
                    non_zero_totals.append(tot)
            cur += timedelta(days=1)

        non_zero_totals.sort()

        def calc_level(tot: int) -> int:
            if tot <= 0 or not non_zero_totals:
                return 0
            n = len(non_zero_totals)
            q1 = non_zero_totals[int(n * 0.25)]
            q2 = non_zero_totals[int(n * 0.50)]
            q3 = non_zero_totals[int(n * 0.75)]
            if tot <= q1:
                return 1
            if tot <= q2:
                return 2
            if tot <= q3:
                return 3
            return 4

        heatmap_days: list[dict[str, Any]] = []
        active_days_count = 0
        cur = start_date
        while cur <= end_date:
            d_str = cur.strftime("%Y-%m-%d")
            is_future = cur > today_date
            if d_str in daily_map and not is_future:
                r = daily_map[d_str]
                tot = r["input"] + r["cache"] + r["output"]
                denom = r["input"] + r["cache"]
                top_m = max(r["models"].items(), key=lambda x: x[1])[0] if r["models"] else ""
                if tot > 0:
                    active_days_count += 1
                heatmap_days.append({
                    "date": d_str,
                    "label": cur.strftime("%b %d"),
                    "month": cur.strftime("%b"),
                    "day": cur.day,
                    "weekday": cur.weekday(),
                    "future": False,
                    "today": cur == today_date,
                    "total": tot,
                    "input": r["input"],
                    "cache": r["cache"],
                    "output": r["output"],
                    "turns": r["turns"],
                    "sessions": len(r["sessions"]),
                    "cache_hit_pct": round((r["cache"] / denom) * 100, 1) if denom > 0 else 0.0,
                    "cost": round(r["cost"], 4),
                    "top_model": format_model_name(top_m) if top_m else "—",
                    "level": calc_level(tot),
                })
            else:
                heatmap_days.append({
                    "date": d_str,
                    "label": cur.strftime("%b %d"),
                    "month": cur.strftime("%b"),
                    "day": cur.day,
                    "weekday": cur.weekday(),
                    "future": is_future,
                    "today": cur == today_date,
                    "total": 0,
                    "input": 0,
                    "cache": 0,
                    "output": 0,
                    "turns": 0,
                    "sessions": 0,
                    "cache_hit_pct": 0.0,
                    "cost": 0.0,
                    "top_model": "—",
                    "level": 0,
                })
            cur += timedelta(days=1)

        models_out = []
        grand_total = kpi["input"] + kpi["cache"] + kpi["output"]
        for m in models_agg.values():
            m_total = m["input"] + m["cache"] + m["output"]
            m_denom = m["input"] + m["cache"]
            models_out.append({
                **m,
                "total": m_total,
                "share_pct": round((m_total / grand_total) * 100, 1) if grand_total > 0 else 0.0,
                "cache_hit_pct": round((m["cache"] / m_denom) * 100, 1) if m_denom > 0 else 0.0,
                "cost": round(m["cost"], 4),
            })
        models_out.sort(key=lambda x: x["total"], reverse=True)

        if sort_by == "tokens":
            sessions_list.sort(key=lambda x: x["total"], reverse=True)
        else:
            sessions_list.sort(key=lambda x: x["last_ts"], reverse=True)

        w5_total = win_5h["input"] + win_5h["cache"] + win_5h["output"]
        w7_total = win_7d["input"] + win_7d["cache"] + win_7d["output"]
        w5_reset_sec = max(0, int((win_5h["oldest_ts"] + 5 * 3600) - now)) if win_5h["oldest_ts"] else 0

        kpi_denom = kpi["input"] + kpi["cache"]
        cache_hit_pct = round((kpi["cache"] / kpi_denom) * 100, 1) if kpi_denom > 0 else 0.0
        elapsed_ms = round((time.perf_counter() - t0) * 1000, 1)

        selected_day_detail = None
        if selected_date:
            for item in heatmap_days:
                if item["date"] == selected_date:
                    selected_day_detail = item
                    break

        # Compute activity insights (streaks, peak day, active avg, cache savings, 24h rhythm)
        active_date_objs = sorted(
            datetime.strptime(ds, "%Y-%m-%d").date()
            for ds, r in daily_map.items()
            if (r["input"] + r["cache"] + r["output"]) > 0
        )
        longest_streak = 0
        run = 0
        prev_d = None
        for d_obj in active_date_objs:
            if prev_d is not None and (d_obj - prev_d).days == 1:
                run += 1
            else:
                run = 1
            if run > longest_streak:
                longest_streak = run
            prev_d = d_obj

        active_set = set(active_date_objs)
        current_streak = 0
        probe = today_date if today_date in active_set else (today_date - timedelta(days=1))
        while probe in active_set:
            current_streak += 1
            probe -= timedelta(days=1)

        peak_day_info = {"date": "—", "label": "—", "total": 0}
        for ds, r in daily_map.items():
            tot = r["input"] + r["cache"] + r["output"]
            if tot > peak_day_info["total"]:
                d_obj = datetime.strptime(ds, "%Y-%m-%d").date()
                peak_day_info = {"date": ds, "label": d_obj.strftime("%b %d"), "total": tot}

        total_active_days_all = len(active_date_objs)
        active_daily_avg = int(all_tokens_total / total_active_days_all) if total_active_days_all > 0 else 0
        avg_per_turn = int(all_tokens_total / all_turns_total) if all_turns_total > 0 else 0

        max_hour_val = max(hourly_all) if hourly_all else 0
        peak_hour_idx = hourly_all.index(max_hour_val) if max_hour_val > 0 else -1
        hourly_profile = []
        for h in range(24):
            val = hourly_all[h]
            ratio = (val / max_hour_val) if max_hour_val > 0 else 0.0
            lv = 0 if val == 0 else (1 if ratio <= 0.25 else (2 if ratio <= 0.55 else (3 if ratio <= 0.82 else 4)))
            hourly_profile.append({
                "hour": h,
                "label": f"{h:02d}:00",
                "total": val,
                "turns": hourly_turns[h],
                "pct": round(ratio * 100, 1),
                "level": lv,
            })

        return {
            "generated_at": now_dt.strftime("%H:%M:%S"),
            "scan_ms": elapsed_ms,
            "range": range_key,
            "sort_by": sort_by,
            "selected_date": selected_date,
            "selected_day": selected_day_detail,
            "total_transcript_files": total_files,
            "active_sessions": len(sessions_list),
            "active_days_12w": active_days_count,
            "windows": {
                "h5": {
                    "total": w5_total,
                    "turns": win_5h["turns"],
                    "reset_sec": w5_reset_sec,
                },
                "d7": {
                    "total": w7_total,
                    "turns": win_7d["turns"],
                },
            },
            "kpi": {
                "total": grand_total,
                "effective": kpi["input"] + kpi["output"],
                "input": kpi["input"],
                "cache": kpi["cache"],
                "output": kpi["output"],
                "turns": kpi["turns"],
                "cache_hit_pct": cache_hit_pct,
                "cost": round(kpi["cost"], 4),
                "saved": round(kpi["saved"], 4),
            },
            "insights": {
                "current_streak": current_streak,
                "longest_streak": longest_streak,
                "peak_day": peak_day_info,
                "active_daily_avg": active_daily_avg,
                "avg_per_turn": avg_per_turn,
                "cache_saved_all": round(all_saved_total, 2),
                "peak_hour": f"{peak_hour_idx:02d}:00" if peak_hour_idx >= 0 else "—",
                "hourly_profile": hourly_profile,
            },
            "timeline": timeline,
            "heatmap": heatmap_days,
            "models": models_out,
            "sessions": sessions_list[:25],
        }


STORE = IncrementalTranscriptStore(BRAIN_DIR, CACHE_FILE)
mcp = FastMCP("token-monitor")

PANE_META = {
    "ui": {"resourceUri": APP_URI},
    "com.google.antigravity/ui": {
        "entrypoints": [
            {
                "type": "aux_pane",
                "title": "Token Monitor",
                "hideFloatingComposer": True,
            },
            {
                "type": "global",
                "title": "Token Monitor",
            },
        ]
    },
}

APP_ONLY_META = {
    "ui": {"visibility": ["app"]},
}


@mcp.resource(
    APP_URI,
    name="Token Monitor Dashboard",
    mime_type="text/html;profile=mcp-app",
    meta={"ui": {"prefersBorder": False}},
)
def dashboard_html() -> str:
    return UI_HTML_PATH.read_text(encoding="utf-8")


@mcp.tool(
    name="open_token_monitor",
    title="Token Monitor",
    description="Open the local Antigravity Token Monitor dashboard in the side pane with interactive daily heatmap, timeline chart, model breakdown, and session inspector.",
    meta=PANE_META,
    structured_output=True,
)
def open_token_monitor(range: str = "7d", sort_by: str = "recent", selected_date: str | None = None) -> dict[str, Any]:
    return STORE.build_report(range_key=range, sort_by=sort_by, selected_date=selected_date)


@mcp.tool(
    name="get_token_stats",
    title="Get Token Stats",
    description="App-only tool for refreshing local token usage statistics and single-day drilldown.",
    meta=APP_ONLY_META,
    structured_output=True,
)
def get_token_stats(range: str = "7d", sort_by: str = "recent", selected_date: str | None = None) -> dict[str, Any]:
    return STORE.build_report(range_key=range, sort_by=sort_by, selected_date=selected_date)


if __name__ == "__main__":
    mcp.run(transport="stdio")
