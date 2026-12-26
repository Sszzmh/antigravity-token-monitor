import argparse
import glob
import json
import os
import re
import sqlite3
import sys
import time
from collections import Counter, defaultdict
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
DEFAULT_CODEX_DIR = Path.home() / ".codex" / "sessions"
DEFAULT_CLAUDE_DIR = Path.home() / ".claude" / "projects"
DEFAULT_WORKBUDDY_DIR = Path.home() / ".workbuddy" / "projects"
DEFAULT_WORKBUDDY_DB = Path.home() / ".workbuddy" / "workbuddy.db"

MODEL_PRICING: list[tuple[str, tuple[float, float, float]]] = [
    ("claude-opus", (15.0, 1.5, 75.0)),
    ("claude-sonnet", (3.0, 0.3, 15.0)),
    ("claude-haiku", (0.8, 0.08, 4.0)),
    ("neon", (2.5, 0.25, 15.0)),
    ("carbon", (2.0, 0.20, 12.0)),
    ("hydrogen", (0.35, 0.035, 1.5)),
    ("helium", (1.25, 0.125, 10.0)),
    ("gpt-5", (2.5, 0.25, 15.0)),
    ("o3", (2.0, 0.50, 8.0)),
    ("deepseek", (0.27, 0.07, 1.1)),
    ("mimo", (0.30, 0.06, 1.2)),
    ("glm", (0.50, 0.10, 2.0)),
    ("qwen", (0.40, 0.08, 1.6)),
]
DEFAULT_PRICING = (1.5, 0.15, 8.0)

SUBAGENT_RE = re.compile(
    r'Created the following subagent:\s*\{[^}]*"conversationId"\s*:\s*"([0-9a-fA-F-]+)"',
    re.DOTALL,
)
DOC_EXTS = {".docx", ".doc", ".pdf", ".md", ".pptx", ".ppt", ".xlsx", ".xls", ".txt", ".tex"}
CODE_EXTS = {
    ".py", ".kt", ".kts", ".java", ".js", ".ts", ".tsx", ".jsx", ".html", ".css",
    ".c", ".cpp", ".h", ".hpp", ".v", ".sv", ".rs", ".go", ".sh", ".ps1",
    ".json", ".yaml", ".yml", ".toml", ".xml", ".gradle", ".sql", ".vue", ".svelte",
}


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Antigravity Token Monitor MCP App")
    parser.add_argument("--data-dir", default=str(PLUGIN_ROOT / ".data"))
    parser.add_argument("--brain-dir", default=str(DEFAULT_BRAIN_DIR))
    parser.add_argument("--codex-dir", default=str(DEFAULT_CODEX_DIR))
    parser.add_argument("--claude-dir", default=str(DEFAULT_CLAUDE_DIR))
    parser.add_argument("--workbuddy-dir", default=str(DEFAULT_WORKBUDDY_DIR))
    parser.add_argument("--workbuddy-db", default=str(DEFAULT_WORKBUDDY_DB))
    args, _ = parser.parse_known_args()
    return args


ARGS = parse_args()
DATA_DIR = Path(ARGS.data_dir)
BRAIN_DIR = Path(ARGS.brain_dir)
CODEX_DIR = Path(ARGS.codex_dir)
CLAUDE_DIR = Path(ARGS.claude_dir)
WORKBUDDY_DIR = Path(ARGS.workbuddy_dir)
WORKBUDDY_DB = Path(ARGS.workbuddy_db)
DATA_DIR.mkdir(parents=True, exist_ok=True)
CACHE_FILE = DATA_DIR / "transcript_cache_v4.json"


def estimate_cost(model: str, inp: int, cache_read: int, out: int) -> float:
    m = (model or "").lower()
    in_p, cache_p, out_p = DEFAULT_PRICING
    for key, prices in MODEL_PRICING:
        if key in m:
            in_p, cache_p, out_p = prices
            break
    return (inp * in_p + cache_read * cache_p + out * out_p) / 1_000_000.0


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
            "deepseek", "flash", "pro", "codex", "gpt",
            "mimo", "glm", "qwen", "kimi", "workbuddy", "auto",
        ):
            pretty.append(p.upper() if p.lower() in ("gpt", "glm") else p.capitalize())
        else:
            pretty.append(p)
    return " ".join(pretty)


def decode_tool_arg(val: Any) -> str:
    if val is None:
        return ""
    s = str(val).strip()
    if len(s) >= 2 and s[0] == '"' and s[-1] == '"':
        try:
            decoded = json.loads(s)
            if isinstance(decoded, str):
                return decoded.strip()
        except Exception:
            return s[1:-1].strip()
    return s


def extract_user_prompt(content: str, max_len: int = 120) -> str:
    if not content:
        return ""
    m = re.search(r"<USER_REQUEST>\s*(.*?)\s*</USER_REQUEST>", content, re.DOTALL)
    text = m.group(1) if m else content
    text = re.sub(r"\s+", " ", text).strip()
    if len(text) > max_len:
        text = text[: max_len - 1] + "…"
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


def infer_project_from_path(raw_path: str) -> str | None:
    if not raw_path:
        return None
    norm = raw_path.replace("\\", "/").strip()
    low = norm.lower()
    # Skip internal config/skills/brain/temp paths
    skip_markers = (
        "/.gemini/antigravity/brain/",
        "/.gemini/config/",
        "/.agents/skills/",
        "/.codex/",
        "/appdata/",
        "/windows/",
        "/temp/",
    )
    for mk in skip_markers:
        if mk in low:
            return None

    parts = [p for p in norm.split("/") if p]
    if not parts:
        return None

    # .gemini/antigravity/scratch/<project>/...
    for idx, p in enumerate(parts):
        if p.lower() == "scratch" and idx + 1 < len(parts):
            nxt = parts[idx + 1]
            if "." not in nxt or idx + 2 < len(parts):
                return nxt

    # Desktop/Sum/<subproject> or Desktop/<folder>
    for idx, p in enumerate(parts):
        if p.lower() == "desktop" and idx + 1 < len(parts):
            nxt = parts[idx + 1]
            if nxt.lower() == "sum" and idx + 2 < len(parts):
                sub = parts[idx + 2]
                return Path(sub).stem if "." in sub and idx + 3 == len(parts) else sub
            if idx + 2 < len(parts):
                return nxt
            return Path(nxt).stem

    # Root drive project like E:/Settle/...
    if len(parts) >= 2 and parts[0].endswith(":"):
        top = parts[1]
        if top.lower() not in ("users", "program files", "program files (x86)", "windows"):
            return top

    # Fallback: parent folder name
    if len(parts) >= 2:
        parent = parts[-2]
        if parent.lower() not in ("asus", "users", "src", "app", "main", "java", "com"):
            return parent
    return None


def classify_work_type(
    tools_counter: dict[str, int],
    edited_files: dict[str, dict[str, int]],
    subagent_types: list[str],
) -> str:
    """
    Pure local rule-based classification:
    - 'code': coding & engineering (edit/write code files or run_command + edits)
    - 'doc': writing documents / reports (.docx, .pdf, .md, .pptx, .xlsx)
    - 'research': browsing / web search / browser subagent
    - 'qa': pure Q&A / reading / discussion
    """
    doc_edits = 0
    code_edits = 0
    for fpath, counts in edited_files.items():
        ext = Path(fpath).suffix.lower()
        ops = counts.get("w", 0) + counts.get("e", 0)
        if ext in DOC_EXTS:
            doc_edits += ops
        elif ext in CODE_EXTS:
            code_edits += ops
        else:
            code_edits += ops

    web_ops = (
        tools_counter.get("search_web", 0)
        + tools_counter.get("browser", 0)
        + sum(1 for st in subagent_types if st in ("browser", "research")) * 2
    )
    cmd_ops = tools_counter.get("run_command", 0)

    if doc_edits > 0 and doc_edits >= code_edits and code_edits <= 2:
        return "doc"
    if code_edits > 0 or cmd_ops >= 3:
        return "code"
    if web_ops >= 2:
        return "research"
    return "qa"


class IncrementalTranscriptStore:
    """Reads Antigravity + Codex + Claude Code + WorkBuddy logs incrementally."""

    def __init__(
        self,
        brain_dir: Path,
        codex_dir: Path,
        claude_dir: Path,
        workbuddy_dir: Path,
        workbuddy_db: Path,
        cache_file: Path,
    ):
        self.brain_dir = brain_dir
        self.codex_dir = codex_dir
        self.claude_dir = claude_dir
        self.workbuddy_dir = workbuddy_dir
        self.workbuddy_db = workbuddy_db
        self.cache_file = cache_file
        self.files: dict[str, dict[str, Any]] = {}
        self._wb_meta_mtime: float = 0.0
        self._wb_meta: dict[str, dict[str, str]] = {}
        self._load_disk_cache()

    def _load_disk_cache(self) -> None:
        if not self.cache_file.exists():
            return
        try:
            data = json.loads(self.cache_file.read_text(encoding="utf-8"))
            if isinstance(data, dict) and data.get("version") == 4:
                self.files = data.get("files", {})
        except Exception:
            self.files = {}

    def _save_disk_cache(self) -> None:
        try:
            tmp = self.cache_file.with_suffix(".tmp")
            payload = {"version": 4, "updated_at": time.time(), "files": self.files}
            tmp.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
            tmp.replace(self.cache_file)
        except Exception:
            pass

    def _sync_antigravity(self, seen: set[str]) -> tuple[int, bool]:
        pattern = str(self.brain_dir / "*" / ".system_generated" / "logs" / "transcript.jsonl")
        paths = glob.glob(pattern)
        dirty = False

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
                    "source": "antigravity",
                    "conv_id": conv_id,
                    "title": "",
                    "prompts": [],          # list of [ts, text]
                    "edited_files": {},     # path -> {"w": int, "e": int}
                    "project_votes": {},    # project_name -> weight
                    "tools": {},            # tool_name -> count
                    "subagent_types": [],
                    "children": [],
                    "write_ops": 0,
                    "edit_ops": 0,
                    "offset": 0,
                    "size": 0,
                    "mtime": 0.0,
                    "events": [],           # [ts, model, inp, cache_r, out, think_chars]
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

            children_set = set(entry.get("children", []))
            proj_votes: dict[str, int] = entry.get("project_votes", {})
            edited_files: dict[str, dict[str, int]] = entry.get("edited_files", {})
            tools_map: dict[str, int] = entry.get("tools", {})
            prompts: list[list[Any]] = entry.get("prompts", [])
            sub_types: list[str] = entry.get("subagent_types", [])

            for raw_line in processable.splitlines():
                if not raw_line.strip():
                    continue
                try:
                    obj = json.loads(raw_line.decode("utf-8", errors="replace"))
                except Exception:
                    continue

                otype = str(obj.get("type") or "")
                content_str = str(obj.get("content") or "")
                ts_raw = parse_iso_ts(str(obj.get("created_at") or ""))

                if otype == "USER_INPUT":
                    pt = extract_user_prompt(content_str, max_len=140)
                    if pt:
                        if not entry["title"]:
                            entry["title"] = pt[:72] + ("…" if len(pt) > 72 else "")
                        if len(prompts) < 40:
                            prompts.append([round(ts_raw or st.st_mtime, 1), pt])

                if otype == "GENERIC" and "Created the following subagent:" in content_str:
                    for cid in SUBAGENT_RE.findall(content_str):
                        if cid and cid != conv_id:
                            children_set.add(cid)

                raw_tools = obj.get("tool_calls") or []
                if isinstance(raw_tools, list):
                    for tc in raw_tools:
                        if not isinstance(tc, dict):
                            continue
                        tname = str(tc.get("name") or "").strip()
                        if not tname:
                            continue
                        tools_map[tname] = int(tools_map.get(tname, 0)) + 1
                        args = tc.get("args") if isinstance(tc.get("args"), dict) else {}

                        if tname == "invoke_subagent":
                            st_name = decode_tool_arg(args.get("TypeName")).lower()
                            if st_name and len(sub_types) < 30:
                                sub_types.append(st_name)

                        if tname in ("write_file", "edit_file", "read_file"):
                            fpath = decode_tool_arg(args.get("Path"))
                            if fpath:
                                proj = infer_project_from_path(fpath)
                                if proj:
                                    w = 3 if tname in ("write_file", "edit_file") else 1
                                    proj_votes[proj] = int(proj_votes.get(proj, 0)) + w
                                if tname == "write_file":
                                    entry["write_ops"] = int(entry.get("write_ops", 0)) + 1
                                    rec = edited_files.setdefault(fpath, {"w": 0, "e": 0})
                                    rec["w"] += 1
                                elif tname == "edit_file":
                                    entry["edit_ops"] = int(entry.get("edit_ops", 0)) + 1
                                    rec = edited_files.setdefault(fpath, {"w": 0, "e": 0})
                                    rec["e"] += 1

                if "input_tokens" in obj or "output_tokens" in obj or "cache_read_tokens" in obj:
                    inp = int(obj.get("input_tokens") or 0)
                    cache_r = int(obj.get("cache_read_tokens") or 0)
                    out = int(obj.get("output_tokens") or 0)
                    if inp == 0 and cache_r == 0 and out == 0:
                        continue
                    ts = ts_raw if ts_raw > 0 else st.st_mtime
                    thinking_val = obj.get("thinking")
                    think_chars = len(thinking_val) if isinstance(thinking_val, str) else 0
                    entry["events"].append([
                        round(ts, 1),
                        str(obj.get("model") or "unknown"),
                        inp,
                        cache_r,
                        out,
                        think_chars,
                    ])

            entry["children"] = sorted(children_set)
            entry["project_votes"] = proj_votes
            entry["edited_files"] = edited_files
            entry["tools"] = tools_map
            entry["prompts"] = prompts
            entry["subagent_types"] = sub_types
            entry["offset"] = actual_offset
            entry["size"] = st.st_size
            entry["mtime"] = st.st_mtime
            self.files[p] = entry
            dirty = True

        return len(paths), dirty

    def _sync_codex(self, seen: set[str]) -> tuple[int, bool]:
        if not self.codex_dir.exists():
            return 0, False
        paths = [str(p) for p in self.codex_dir.rglob("*.jsonl")]
        dirty = False

        for p in paths:
            seen.add(p)
            try:
                st = os.stat(p)
            except OSError:
                continue

            entry = self.files.get(p)
            if entry and entry.get("size") == st.st_size and entry.get("mtime") == st.st_mtime:
                continue

            if not entry or st.st_size < entry.get("offset", 0):
                entry = {
                    "source": "codex",
                    "conv_id": f"codex-{Path(p).stem[-12:]}",
                    "title": "",
                    "prompts": [],
                    "edited_files": {},
                    "project_votes": {},
                    "tools": {},
                    "subagent_types": [],
                    "children": [],
                    "write_ops": 0,
                    "edit_ops": 0,
                    "last_model": "codex",
                    "seen_resp_ids": [],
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

            seen_resp = set(entry.get("seen_resp_ids", []))
            last_model = str(entry.get("last_model") or "codex")
            proj_votes: dict[str, int] = entry.get("project_votes", {})
            prompts: list[list[Any]] = entry.get("prompts", [])

            for raw_line in processable.splitlines():
                if not raw_line.strip():
                    continue
                try:
                    obj = json.loads(raw_line.decode("utf-8", errors="replace"))
                except Exception:
                    continue

                otype = str(obj.get("type") or "")
                payload = obj.get("payload") if isinstance(obj.get("payload"), dict) else {}
                ts_raw = parse_iso_ts(str(obj.get("timestamp") or ""))

                if otype == "session_meta":
                    sid = str(payload.get("session_id") or payload.get("id") or "")
                    if sid:
                        entry["conv_id"] = f"codex-{sid}"
                    cwd = str(payload.get("cwd") or "")
                    if cwd:
                        proj = infer_project_from_path(cwd + "/dummy")
                        if proj:
                            proj_votes[proj] = int(proj_votes.get(proj, 0)) + 5
                elif otype == "world_state":
                    cm = (payload.get("state") or {}).get("collaboration_mode") or {}
                    if isinstance(cm, dict) and cm.get("model"):
                        last_model = str(cm["model"])
                elif otype == "response_item":
                    if payload.get("role") == "user":
                        content = payload.get("content")
                        if isinstance(content, list):
                            for blk in content:
                                if isinstance(blk, dict) and blk.get("text"):
                                    pt = extract_user_prompt(str(blk["text"]), max_len=140)
                                    if pt and not pt.startswith("#"):
                                        if not entry["title"]:
                                            entry["title"] = pt[:72] + ("…" if len(pt) > 72 else "")
                                        if len(prompts) < 40:
                                            prompts.append([round(ts_raw or st.st_mtime, 1), pt])
                                        break
                elif otype == "token_usage_record":
                    rid = str(payload.get("response_id") or "")
                    if rid and rid in seen_resp:
                        continue
                    if rid:
                        seen_resp.add(rid)
                    usage = payload.get("usage") if isinstance(payload.get("usage"), dict) else {}
                    raw_in = int(usage.get("input_tokens") or 0)
                    cache_r = int(usage.get("cached_input_tokens") or 0)
                    inp = max(0, raw_in - cache_r)
                    out = int(usage.get("output_tokens") or 0)
                    reason_out = int(usage.get("reasoning_output_tokens") or 0)
                    if inp == 0 and cache_r == 0 and out == 0:
                        continue
                    model = str(payload.get("model") or last_model or "codex")
                    last_model = model
                    ts = ts_raw if ts_raw > 0 else st.st_mtime
                    entry["events"].append([
                        round(ts, 1),
                        model,
                        inp,
                        cache_r,
                        out,
                        reason_out * 4,
                    ])

            entry["project_votes"] = proj_votes
            entry["prompts"] = prompts
            entry["last_model"] = last_model
            entry["seen_resp_ids"] = list(seen_resp)[-500:]
            entry["offset"] = actual_offset
            entry["size"] = st.st_size
            entry["mtime"] = st.st_mtime
            self.files[p] = entry
            dirty = True

        return len(paths), dirty

    def _sync_claude(self, seen: set[str]) -> tuple[int, bool]:
        if not self.claude_dir.exists():
            return 0, False
        paths = [str(p) for p in self.claude_dir.rglob("*.jsonl")]
        dirty = False

        for p in paths:
            seen.add(p)
            try:
                st = os.stat(p)
            except OSError:
                continue

            entry = self.files.get(p)
            if entry and entry.get("size") == st.st_size and entry.get("mtime") == st.st_mtime:
                continue

            stem = Path(p).stem
            if not entry or st.st_size < entry.get("offset", 0):
                entry = {
                    "source": "claude",
                    "conv_id": f"claude-{stem}",
                    "title": "",
                    "prompts": [],
                    "edited_files": {},
                    "project_votes": {},
                    "tools": {},
                    "subagent_types": [],
                    "children": [],
                    "write_ops": 0,
                    "edit_ops": 0,
                    "msg_usage": {},  # msg_id -> [ts, model, inp, cache_r, out, think_chars]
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

            proj_votes: dict[str, int] = entry.get("project_votes", {})
            edited_files: dict[str, dict[str, int]] = entry.get("edited_files", {})
            tools_map: dict[str, int] = entry.get("tools", {})
            prompts: list[list[Any]] = entry.get("prompts", [])
            msg_usage: dict[str, list[Any]] = entry.get("msg_usage", {})
            extra_events: list[list[Any]] = entry.get("extra_events", [])

            for raw_line in processable.splitlines():
                if not raw_line.strip():
                    continue
                try:
                    obj = json.loads(raw_line.decode("utf-8", errors="replace"))
                except Exception:
                    continue

                otype = str(obj.get("type") or "")
                ts_raw = parse_iso_ts(str(obj.get("timestamp") or ""))
                ts = ts_raw if ts_raw > 0 else st.st_mtime

                cwd = str(obj.get("cwd") or "")
                if cwd:
                    proj = infer_project_from_path(cwd + "/dummy")
                    if proj:
                        proj_votes[proj] = int(proj_votes.get(proj, 0)) + 1

                if otype == "ai-title":
                    at = str(obj.get("aiTitle") or "").strip()
                    if at:
                        entry["title"] = at[:72] + ("…" if len(at) > 72 else "")
                elif otype == "user":
                    msg = obj.get("message") if isinstance(obj.get("message"), dict) else {}
                    content = msg.get("content")
                    pt = ""
                    if isinstance(content, str):
                        pt = extract_user_prompt(content, max_len=140)
                    elif isinstance(content, list):
                        for blk in content:
                            if isinstance(blk, dict) and blk.get("type") == "text" and blk.get("text"):
                                cand = extract_user_prompt(str(blk["text"]), max_len=140)
                                if cand and not cand.startswith("<"):
                                    pt = cand
                                    break
                    if pt:
                        if not entry["title"]:
                            entry["title"] = pt[:72] + ("…" if len(pt) > 72 else "")
                        if len(prompts) < 40:
                            prompts.append([round(ts, 1), pt])
                elif otype == "assistant":
                    msg = obj.get("message") if isinstance(obj.get("message"), dict) else {}
                    content = msg.get("content")
                    think_chars = 0
                    if isinstance(content, list):
                        for blk in content:
                            if not isinstance(blk, dict):
                                continue
                            btype = blk.get("type")
                            if btype == "thinking" and isinstance(blk.get("thinking"), str):
                                think_chars += len(blk["thinking"])
                            elif btype == "tool_use":
                                tname = str(blk.get("name") or "").strip()
                                if not tname:
                                    continue
                                norm_t = (
                                    "run_command" if tname in ("Bash", "PowerShell")
                                    else ("search_web" if tname in ("WebSearch", "WebFetch") else tname)
                                )
                                tools_map[norm_t] = int(tools_map.get(norm_t, 0)) + 1
                                tinp = blk.get("input") if isinstance(blk.get("input"), dict) else {}
                                fpath = str(tinp.get("file_path") or tinp.get("path") or "").strip()
                                if fpath:
                                    proj = infer_project_from_path(fpath)
                                    if proj:
                                        w = 3 if tname in ("Write", "Edit", "MultiEdit", "NotebookEdit") else 1
                                        proj_votes[proj] = int(proj_votes.get(proj, 0)) + w
                                    if tname == "Write":
                                        entry["write_ops"] = int(entry.get("write_ops", 0)) + 1
                                        rec = edited_files.setdefault(fpath, {"w": 0, "e": 0})
                                        rec["w"] += 1
                                    elif tname in ("Edit", "MultiEdit", "NotebookEdit"):
                                        entry["edit_ops"] = int(entry.get("edit_ops", 0)) + 1
                                        rec = edited_files.setdefault(fpath, {"w": 0, "e": 0})
                                        rec["e"] += 1

                    usage = msg.get("usage")
                    if isinstance(usage, dict):
                        inp = int(usage.get("input_tokens") or 0) + int(usage.get("cache_creation_input_tokens") or 0)
                        cache_r = int(usage.get("cache_read_input_tokens") or 0)
                        out = int(usage.get("output_tokens") or 0)
                        if inp == 0 and cache_r == 0 and out == 0:
                            continue
                        out_det = usage.get("output_tokens_details") if isinstance(usage.get("output_tokens_details"), dict) else {}
                        think_tok = int(out_det.get("thinking_tokens") or 0)
                        if think_tok > 0 and think_chars == 0:
                            think_chars = think_tok * 4
                        model = str(msg.get("model") or "claude")
                        mid = str(msg.get("id") or obj.get("requestId") or "")
                        ev = [round(ts, 1), model, inp, cache_r, out, think_chars]
                        if mid:
                            prev = msg_usage.get(mid)
                            if not prev or out >= prev[4]:
                                if prev and prev[5] > ev[5]:
                                    ev[5] = prev[5]
                                msg_usage[mid] = ev
                        else:
                            extra_events.append(ev)

            all_evs = list(msg_usage.values()) + extra_events
            all_evs.sort(key=lambda x: x[0])
            entry["events"] = all_evs
            entry["msg_usage"] = msg_usage
            entry["extra_events"] = extra_events
            entry["project_votes"] = proj_votes
            entry["edited_files"] = edited_files
            entry["tools"] = tools_map
            entry["prompts"] = prompts
            entry["offset"] = actual_offset
            entry["size"] = st.st_size
            entry["mtime"] = st.st_mtime
            self.files[p] = entry
            dirty = True

        return len(paths), dirty

    def _load_workbuddy_meta(self) -> dict[str, dict[str, str]]:
        if not self.workbuddy_db.exists():
            return self._wb_meta
        try:
            st = os.stat(self.workbuddy_db)
            if st.st_mtime == self._wb_meta_mtime and self._wb_meta:
                return self._wb_meta
            con = sqlite3.connect(f"file:{self.workbuddy_db}?mode=ro", uri=True)
            rows = con.execute("SELECT id, title, custom_title, cwd, model FROM sessions").fetchall()
            con.close()
            meta: dict[str, dict[str, str]] = {}
            for sid, title, ctitle, cwd, model in rows:
                if sid:
                    meta[str(sid)] = {
                        "title": str(ctitle or title or "").strip(),
                        "cwd": str(cwd or "").strip(),
                        "model": str(model or "").strip(),
                    }
            self._wb_meta = meta
            self._wb_meta_mtime = st.st_mtime
        except Exception:
            pass
        return self._wb_meta

    def _sync_workbuddy(self, seen: set[str]) -> tuple[int, bool]:
        if not self.workbuddy_dir.exists():
            return 0, False
        paths = [str(p) for p in self.workbuddy_dir.rglob("*.jsonl")]
        wb_meta = self._load_workbuddy_meta()
        dirty = False
        sys_rem_re = re.compile(r"<system-reminder[^>]*>.*?</system-reminder>", re.DOTALL)

        for p in paths:
            seen.add(p)
            try:
                st = os.stat(p)
            except OSError:
                continue

            entry = self.files.get(p)
            if entry and entry.get("size") == st.st_size and entry.get("mtime") == st.st_mtime:
                continue

            sid = Path(p).stem
            meta = wb_meta.get(sid, {})
            if not entry or st.st_size < entry.get("offset", 0):
                init_title = meta.get("title", "")
                if len(init_title) > 72:
                    init_title = init_title[:71] + "…"
                init_model = meta.get("model", "")
                if not init_model or init_model.lower() == "auto":
                    init_model = "workbuddy-auto"
                entry = {
                    "source": "workbuddy",
                    "conv_id": f"wb-{sid}",
                    "title": init_title,
                    "prompts": [],
                    "edited_files": {},
                    "project_votes": {},
                    "tools": {},
                    "subagent_types": [],
                    "children": [],
                    "write_ops": 0,
                    "edit_ops": 0,
                    "last_model": init_model,
                    "pending_think": 0,
                    "offset": 0,
                    "size": 0,
                    "mtime": 0.0,
                    "events": [],
                }
                if meta.get("cwd"):
                    proj = infer_project_from_path(meta["cwd"] + "/dummy")
                    if proj:
                        entry["project_votes"][proj] = 2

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

            proj_votes: dict[str, int] = entry.get("project_votes", {})
            edited_files: dict[str, dict[str, int]] = entry.get("edited_files", {})
            tools_map: dict[str, int] = entry.get("tools", {})
            prompts: list[list[Any]] = entry.get("prompts", [])
            last_model = str(entry.get("last_model") or "workbuddy-auto")
            pending_think = int(entry.get("pending_think") or 0)

            for raw_line in processable.splitlines():
                if not raw_line.strip():
                    continue
                try:
                    obj = json.loads(raw_line.decode("utf-8", errors="replace"))
                except Exception:
                    continue

                otype = str(obj.get("type") or "")
                ts_val = obj.get("timestamp")
                if isinstance(ts_val, (int, float)) and ts_val > 0:
                    ts = ts_val / 1000.0 if ts_val > 1e12 else float(ts_val)
                elif isinstance(ts_val, str):
                    ts = parse_iso_ts(ts_val) or st.st_mtime
                else:
                    ts = st.st_mtime

                cwd = str(obj.get("cwd") or "")
                if cwd:
                    proj = infer_project_from_path(cwd + "/dummy")
                    if proj:
                        proj_votes[proj] = int(proj_votes.get(proj, 0)) + 1

                if otype == "ai-title":
                    at = str(obj.get("aiTitle") or "").strip()
                    if at:
                        entry["title"] = at[:72] + ("…" if len(at) > 72 else "")
                elif otype == "reasoning":
                    r_txt = obj.get("text") or obj.get("reasoning") or ""
                    if isinstance(r_txt, str):
                        pending_think += len(r_txt)
                    elif isinstance(obj.get("summary"), list):
                        for sb in obj["summary"]:
                            if isinstance(sb, dict) and isinstance(sb.get("text"), str):
                                pending_think += len(sb["text"])
                elif otype == "message" and obj.get("role") == "user":
                    content = obj.get("content")
                    pt = ""
                    if isinstance(content, list):
                        for blk in content:
                            if isinstance(blk, dict) and blk.get("text"):
                                cleaned = sys_rem_re.sub("", str(blk["text"])).strip()
                                cleaned = re.sub(r"</?user_query>|</?user_request>", "", cleaned).strip()
                                if cleaned:
                                    pt = extract_user_prompt(cleaned, max_len=140)
                                    if pt:
                                        break
                    elif isinstance(content, str):
                        cleaned = sys_rem_re.sub("", content).strip()
                        pt = extract_user_prompt(cleaned, max_len=140)
                    if pt:
                        if not entry["title"]:
                            entry["title"] = pt[:72] + ("…" if len(pt) > 72 else "")
                        if len(prompts) < 40:
                            prompts.append([round(ts, 1), pt])
                elif otype == "function_call":
                    tname = str(obj.get("name") or "").strip()
                    if tname:
                        norm_t = (
                            "run_command" if tname in ("Bash", "PowerShell", "execute_command")
                            else ("search_web" if tname in ("WebSearch", "WebFetch", "web_search") else tname)
                        )
                        tools_map[norm_t] = int(tools_map.get(norm_t, 0)) + 1
                        raw_args = obj.get("arguments")
                        args_d: dict[str, Any] = {}
                        if isinstance(raw_args, dict):
                            args_d = raw_args
                        elif isinstance(raw_args, str) and raw_args.startswith("{"):
                            try:
                                parsed_a = json.loads(raw_args)
                                if isinstance(parsed_a, dict):
                                    args_d = parsed_a
                            except Exception:
                                pass
                        fpath = str(args_d.get("file_path") or args_d.get("path") or args_d.get("target_file") or "").strip()
                        if fpath:
                            proj = infer_project_from_path(fpath)
                            if proj:
                                w = 3 if tname in ("Write", "Edit", "MultiEdit", "write_file", "edit_file") else 1
                                proj_votes[proj] = int(proj_votes.get(proj, 0)) + w
                            if tname in ("Write", "write_file"):
                                entry["write_ops"] = int(entry.get("write_ops", 0)) + 1
                                rec = edited_files.setdefault(fpath, {"w": 0, "e": 0})
                                rec["w"] += 1
                            elif tname in ("Edit", "MultiEdit", "edit_file"):
                                entry["edit_ops"] = int(entry.get("edit_ops", 0)) + 1
                                rec = edited_files.setdefault(fpath, {"w": 0, "e": 0})
                                rec["e"] += 1

                msg = obj.get("message") if isinstance(obj.get("message"), dict) else {}
                usage = msg.get("usage") if isinstance(msg.get("usage"), dict) else (obj.get("usage") if isinstance(obj.get("usage"), dict) else None)
                if usage:
                    raw_in = int(usage.get("input_tokens") or usage.get("prompt_tokens") or 0)
                    cache_r = int(usage.get("cache_read_input_tokens") or usage.get("cached_input_tokens") or 0)
                    # WorkBuddy input_tokens includes cache_read_input_tokens (input + output == total)
                    inp = max(0, raw_in - cache_r) if raw_in >= cache_r else raw_in
                    out = int(usage.get("output_tokens") or usage.get("completion_tokens") or 0)
                    if inp == 0 and cache_r == 0 and out == 0:
                        continue
                    model = str(msg.get("model") or obj.get("model") or last_model or "workbuddy-auto")
                    if model.lower() == "auto":
                        model = "workbuddy-auto"
                    last_model = model
                    entry["events"].append([
                        round(ts, 1),
                        model,
                        inp,
                        cache_r,
                        out,
                        pending_think,
                    ])
                    pending_think = 0

            entry["project_votes"] = proj_votes
            entry["edited_files"] = edited_files
            entry["tools"] = tools_map
            entry["prompts"] = prompts
            entry["last_model"] = last_model
            entry["pending_think"] = pending_think
            entry["offset"] = actual_offset
            entry["size"] = st.st_size
            entry["mtime"] = st.st_mtime
            self.files[p] = entry
            dirty = True

        return len(paths), dirty

    def sync(self) -> dict[str, int]:
        seen: set[str] = set()
        ag_count, d1 = self._sync_antigravity(seen)
        cx_count, d2 = self._sync_codex(seen)
        cc_count, d3 = self._sync_claude(seen)
        wb_count, d4 = self._sync_workbuddy(seen)
        dirty = d1 or d2 or d3 or d4

        for k in [k for k in list(self.files.keys()) if k not in seen]:
            del self.files[k]
            dirty = True

        if dirty:
            self._save_disk_cache()

        return {
            "antigravity": ag_count,
            "codex": cx_count,
            "claude": cc_count,
            "workbuddy": wb_count,
            "total": ag_count + cx_count + cc_count + wb_count,
        }

    def _entry_project(self, entry: dict[str, Any]) -> str:
        votes = entry.get("project_votes") or {}
        if not votes:
            return ""
        return max(votes.items(), key=lambda x: x[1])[0]

    def get_session_card(self, session_id: str) -> dict[str, Any]:
        """Returns the Task Archive Card for one session (prompts, edited files, subagents)."""
        self.sync()
        target = None
        by_id: dict[str, dict[str, Any]] = {}
        for entry in self.files.values():
            by_id[entry["conv_id"]] = entry
            if entry["conv_id"] == session_id:
                target = entry

        if not target:
            return {"found": False, "id": session_id}

        local_tz = datetime.now().astimezone().tzinfo or timezone.utc
        prompts_out = [
            {
                "time": datetime.fromtimestamp(ts, tz=local_tz).strftime("%m-%d %H:%M"),
                "text": txt,
            }
            for ts, txt in target.get("prompts", [])
        ]

        files_out = []
        for fpath, counts in (target.get("edited_files") or {}).items():
            p_obj = Path(fpath)
            files_out.append({
                "path": fpath,
                "name": p_obj.name,
                "dir": p_obj.parent.name,
                "writes": counts.get("w", 0),
                "edits": counts.get("e", 0),
                "ops": counts.get("w", 0) + counts.get("e", 0),
            })
        files_out.sort(key=lambda x: x["ops"], reverse=True)

        children_out = []
        for cid in target.get("children", []):
            ch = by_id.get(cid)
            if not ch:
                continue
            ch_tot = sum(e[2] + e[3] + e[4] for e in ch.get("events", []))
            children_out.append({
                "id": cid,
                "short_id": cid[:8],
                "title": ch.get("title") or f"Subagent {cid[:8]}",
                "turns": len(ch.get("events", [])),
                "total": ch_tot,
            })
        children_out.sort(key=lambda x: x["total"], reverse=True)

        work_type = classify_work_type(
            target.get("tools") or {},
            target.get("edited_files") or {},
            target.get("subagent_types") or [],
        )

        return {
            "found": True,
            "id": target["conv_id"],
            "source": target.get("source", "antigravity"),
            "title": target.get("title") or f"Session {target['conv_id'][:8]}",
            "project": self._entry_project(target),
            "work_type": work_type,
            "write_ops": int(target.get("write_ops", 0)),
            "edit_ops": int(target.get("edit_ops", 0)),
            "prompts": prompts_out,
            "files": files_out[:30],
            "children": children_out,
        }

    def build_report(
        self,
        range_key: str = "7d",
        sort_by: str = "recent",
        selected_date: str | None = None,
        source_filter: str = "antigravity",
        query: str = "",
        project_filter: str = "",
    ) -> dict[str, Any]:
        t0 = time.perf_counter()
        counts = self.sync()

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

        source_filter = (source_filter or "antigravity").lower()
        if source_filter not in ("all", "antigravity", "codex", "claude", "workbuddy"):
            source_filter = "antigravity"

        if selected_date and not re.match(r"^\d{4}-\d{2}-\d{2}$", selected_date):
            selected_date = None

        q_low = (query or "").strip().lower()
        proj_filter = (project_filter or "").strip()

        cutoff = (now - range_seconds_map[range_key]) if range_seconds_map[range_key] else 0.0
        cutoff_5h = now - 5 * 3600
        cutoff_7d = now - 7 * 86400

        win_5h_total = 0
        win_7d_total = 0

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

        kpi = {"input": 0, "cache": 0, "output": 0, "turns": 0, "cost": 0.0}
        models_agg: dict[str, dict[str, Any]] = {}
        projects_agg: dict[str, dict[str, Any]] = defaultdict(
            lambda: {"tokens": 0, "turns": 0, "sessions": 0, "cost": 0.0}
        )
        work_types_agg: dict[str, dict[str, Any]] = {
            "code": {"sessions": 0, "tokens": 0},
            "doc": {"sessions": 0, "tokens": 0},
            "research": {"sessions": 0, "tokens": 0},
            "qa": {"sessions": 0, "tokens": 0},
        }

        buckets: dict[str, dict[str, int]] = defaultdict(
            lambda: {"input": 0, "cache": 0, "output": 0, "turns": 0}
        )
        hourly_all = [0] * 24
        hourly_turns = [0] * 24
        all_output_tokens = 0
        all_write_ops = 0
        all_edit_ops = 0

        hourly_mode = bool(selected_date) or (range_key in ("5h", "24h"))

        child_to_parent: dict[str, str] = {}
        for entry in self.files.values():
            for cid in entry.get("children", []):
                child_to_parent[cid] = entry["conv_id"]

        session_records: dict[str, dict[str, Any]] = {}
        search_matches: list[dict[str, Any]] = []
        active_sessions_count = 0

        for entry in self.files.values():
            src = entry.get("source", "antigravity")
            if source_filter != "all" and src != source_filter:
                continue

            conv_id = entry["conv_id"]
            title = entry.get("title") or f"Session {conv_id[:8]}"
            project = self._entry_project(entry)
            work_type = classify_work_type(
                entry.get("tools") or {},
                entry.get("edited_files") or {},
                entry.get("subagent_types") or [],
            )

            all_write_ops += int(entry.get("write_ops", 0))
            all_edit_ops += int(entry.get("edit_ops", 0))

            sess_in = sess_cache = sess_out = sess_turns = 0
            sess_cost = 0.0
            sess_last_ts = 0.0
            sess_models: dict[str, int] = defaultdict(int)
            # Also track all-time totals for global search
            all_s_in = all_s_ca = all_s_out = all_s_turns = 0
            all_s_cost = 0.0
            all_s_last_ts = 0.0
            all_s_models: dict[str, int] = defaultdict(int)

            for ev in entry.get("events", []):
                ts, model, inp, cache_r, out, think_chars = ev
                cost = estimate_cost(model, inp, cache_r, out)
                dt = datetime.fromtimestamp(ts, tz=local_tz)
                d_str = dt.strftime("%Y-%m-%d")

                ev_total = inp + cache_r + out
                hourly_all[dt.hour] += ev_total
                hourly_turns[dt.hour] += 1
                all_output_tokens += out

                all_s_in += inp
                all_s_ca += cache_r
                all_s_out += out
                all_s_turns += 1
                all_s_cost += cost
                if ts > all_s_last_ts:
                    all_s_last_ts = ts
                all_s_models[model] += ev_total

                d_rec = daily_map[d_str]
                d_rec["input"] += inp
                d_rec["cache"] += cache_r
                d_rec["output"] += out
                d_rec["turns"] += 1
                d_rec["cost"] += cost
                d_rec["sessions"].add(conv_id)
                d_rec["models"][model] += ev_total

                if ts >= cutoff_5h:
                    win_5h_total += ev_total
                if ts >= cutoff_7d:
                    win_7d_total += ev_total

                in_scope = (d_str == selected_date) if selected_date else (ts >= cutoff)
                if not in_scope:
                    continue

                kpi["input"] += inp
                kpi["cache"] += cache_r
                kpi["output"] += out
                kpi["turns"] += 1
                kpi["cost"] += cost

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
                        "think_chars": 0,
                    }
                    models_agg[model] = m_agg
                m_agg["input"] += inp
                m_agg["cache"] += cache_r
                m_agg["output"] += out
                m_agg["turns"] += 1
                m_agg["cost"] += cost
                m_agg["think_chars"] += think_chars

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
                sess_models[model] += ev_total

            # Global search across all-time Antigravity sessions when query is non-empty
            if q_low and all_s_turns > 0 and src == "antigravity":
                haystack_parts = [title, project, conv_id]
                haystack_parts.extend(p[1] for p in entry.get("prompts", []))
                haystack_parts.extend(entry.get("edited_files", {}).keys())
                haystack = " ".join(haystack_parts).lower()
                if q_low in haystack:
                    top_m = max(all_s_models.items(), key=lambda x: x[1])[0]
                    denom = all_s_in + all_s_ca
                    search_matches.append({
                        "id": conv_id,
                        "short_id": conv_id[:8],
                        "source": src,
                        "title": title,
                        "project": project,
                        "work_type": work_type,
                        "model": format_model_name(top_m),
                        "total": all_s_in + all_s_ca + all_s_out,
                        "turns": all_s_turns,
                        "cache_hit_pct": round((all_s_ca / denom) * 100, 1) if denom > 0 else 0.0,
                        "cost": round(all_s_cost, 4),
                        "last_ts": all_s_last_ts,
                        "last_time": datetime.fromtimestamp(all_s_last_ts, tz=local_tz).strftime("%m-%d %H:%M"),
                        "files_count": len(entry.get("edited_files") or {}),
                        "children": [],
                        "rollup_total": all_s_in + all_s_ca + all_s_out,
                        "rollup_cost": round(all_s_cost, 4),
                        "rollup_turns": all_s_turns,
                    })

            if sess_turns > 0:
                active_sessions_count += 1
                top_model = max(sess_models.items(), key=lambda x: x[1])[0]
                denom = sess_in + sess_cache
                sess_total = sess_in + sess_cache + sess_out

                if src == "antigravity":
                    proj_key = project if project else "__general__"
                    projects_agg[proj_key]["tokens"] += sess_total
                    projects_agg[proj_key]["turns"] += sess_turns
                    projects_agg[proj_key]["sessions"] += 1
                    projects_agg[proj_key]["cost"] += sess_cost

                work_types_agg[work_type]["sessions"] += 1
                work_types_agg[work_type]["tokens"] += sess_total

                if src == "antigravity":
                    session_records[conv_id] = {
                        "id": conv_id,
                        "short_id": conv_id[:8],
                        "source": src,
                        "title": title,
                        "project": project,
                        "work_type": work_type,
                        "model": format_model_name(top_model),
                        "total": sess_total,
                        "turns": sess_turns,
                        "cache_hit_pct": round((sess_cache / denom) * 100, 1) if denom > 0 else 0.0,
                        "cost": round(sess_cost, 4),
                        "last_ts": sess_last_ts,
                        "last_time": datetime.fromtimestamp(sess_last_ts, tz=local_tz).strftime("%m-%d %H:%M"),
                        "files_count": len(entry.get("edited_files") or {}),
                        "parent_id": child_to_parent.get(conv_id),
                        "children": [],
                        "rollup_total": sess_total,
                        "rollup_cost": round(sess_cost, 4),
                        "rollup_turns": sess_turns,
                    }

        # Roll up child subagent sessions under parent
        top_sessions: list[dict[str, Any]] = []
        attached_children: set[str] = set()
        for cid, rec in session_records.items():
            pid = rec.get("parent_id")
            if pid and pid in session_records and pid != cid:
                parent = session_records[pid]
                parent["children"].append({
                    "id": rec["id"],
                    "short_id": rec["short_id"],
                    "title": rec["title"],
                    "model": rec["model"],
                    "total": rec["total"],
                    "turns": rec["turns"],
                    "last_time": rec["last_time"],
                })
                parent["rollup_total"] += rec["total"]
                parent["rollup_cost"] = round(parent["rollup_cost"] + rec["cost"], 4)
                parent["rollup_turns"] += rec["turns"]
                if rec["last_ts"] > parent["last_ts"]:
                    parent["last_ts"] = rec["last_ts"]
                    parent["last_time"] = rec["last_time"]
                attached_children.add(cid)

        for cid, rec in session_records.items():
            if cid not in attached_children:
                rec["children"].sort(key=lambda x: x["total"], reverse=True)
                if proj_filter:
                    rec_proj = rec["project"] if rec["project"] else "__general__"
                    if rec_proj != proj_filter:
                        continue
                top_sessions.append(rec)

        final_sessions = search_matches if q_low else top_sessions
        if sort_by == "tokens":
            final_sessions.sort(key=lambda x: x["rollup_total"], reverse=True)
        else:
            final_sessions.sort(key=lambda x: x["last_ts"], reverse=True)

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

        # Models
        models_out = []
        grand_total = kpi["input"] + kpi["cache"] + kpi["output"]
        for m in models_agg.values():
            m_total = m["input"] + m["cache"] + m["output"]
            m_denom = m["input"] + m["cache"]
            est_think_tok = int(m["think_chars"] / 3.8)
            think_ratio = round((est_think_tok / max(1, m["output"])) * 100, 1) if m["output"] > 0 else 0.0
            models_out.append({
                "id": m["id"],
                "label": m["label"],
                "total": m_total,
                "turns": m["turns"],
                "avg_per_turn": int(m_total / max(1, m["turns"])),
                "think_ratio_pct": min(999.0, think_ratio),
                "share_pct": round((m_total / grand_total) * 100, 1) if grand_total > 0 else 0.0,
                "cache_hit_pct": round((m["cache"] / m_denom) * 100, 1) if m_denom > 0 else 0.0,
                "cost": round(m["cost"], 4),
            })
        models_out.sort(key=lambda x: x["total"], reverse=True)

        # Projects attribution
        proj_tok_sum = sum(v["tokens"] for v in projects_agg.values())
        projects_out = []
        for pkey, v in projects_agg.items():
            projects_out.append({
                "key": pkey,
                "name": pkey,
                "tokens": v["tokens"],
                "turns": v["turns"],
                "sessions": v["sessions"],
                "cost": round(v["cost"], 4),
                "share_pct": round((v["tokens"] / proj_tok_sum) * 100, 1) if proj_tok_sum > 0 else 0.0,
            })
        projects_out.sort(key=lambda x: x["tokens"], reverse=True)

        # Work types distribution
        wt_sess_sum = sum(v["sessions"] for v in work_types_agg.values())
        wt_tok_sum = sum(v["tokens"] for v in work_types_agg.values())
        work_types_out = []
        for wt_key in ("code", "doc", "research", "qa"):
            v = work_types_agg[wt_key]
            work_types_out.append({
                "key": wt_key,
                "sessions": v["sessions"],
                "tokens": v["tokens"],
                "sess_pct": round((v["sessions"] / wt_sess_sum) * 100, 1) if wt_sess_sum > 0 else 0.0,
                "tok_pct": round((v["tokens"] / wt_tok_sum) * 100, 1) if wt_tok_sum > 0 else 0.0,
            })

        # Activity insights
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

        kpi_denom = kpi["input"] + kpi["cache"]
        cache_hit_pct = round((kpi["cache"] / kpi_denom) * 100, 1) if kpi_denom > 0 else 0.0
        elapsed_ms = round((time.perf_counter() - t0) * 1000, 1)

        selected_day_detail = None
        if selected_date:
            for item in heatmap_days:
                if item["date"] == selected_date:
                    selected_day_detail = item
                    break

        # Approx Chinese/mixed chars from output tokens (~0.75 chars/token)
        est_output_chars = int(all_output_tokens * 0.75)

        return {
            "generated_at": now_dt.strftime("%H:%M:%S"),
            "scan_ms": elapsed_ms,
            "range": range_key,
            "sort_by": sort_by,
            "source_filter": source_filter,
            "query": query,
            "project_filter": proj_filter,
            "selected_date": selected_date,
            "selected_day": selected_day_detail,
            "total_transcript_files": counts["total"],
            "source_counts": counts,
            "active_sessions": active_sessions_count,
            "active_days_12w": active_days_count,
            "windows": {
                "h5": {"total": win_5h_total},
                "d7": {"total": win_7d_total},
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
            },
            "insights": {
                "current_streak": current_streak,
                "longest_streak": longest_streak,
                "peak_day": peak_day_info,
                "write_ops": all_write_ops,
                "edit_ops": all_edit_ops,
                "file_ops_total": all_write_ops + all_edit_ops,
                "est_output_chars": est_output_chars,
                "peak_hour": f"{peak_hour_idx:02d}:00" if peak_hour_idx >= 0 else "—",
                "hourly_profile": hourly_profile,
            },
            "projects": projects_out[:10],
            "work_types": work_types_out,
            "timeline": timeline,
            "heatmap": heatmap_days,
            "models": models_out,
            "sessions": final_sessions[:40],
            "search_total_matches": len(search_matches) if q_low else len(top_sessions),
        }


STORE = IncrementalTranscriptStore(
    BRAIN_DIR, CODEX_DIR, CLAUDE_DIR, WORKBUDDY_DIR, WORKBUDDY_DB, CACHE_FILE
)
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
    description="Open the local Antigravity & Codex Token Monitor dashboard with daily heatmap, project attribution, work-type breakdown, global session search, and task archive cards.",
    meta=PANE_META,
    structured_output=True,
)
def open_token_monitor(
    range: str = "7d",
    sort_by: str = "recent",
    selected_date: str | None = None,
    source_filter: str = "antigravity",
    query: str = "",
    project_filter: str = "",
) -> dict[str, Any]:
    return STORE.build_report(
        range_key=range,
        sort_by=sort_by,
        selected_date=selected_date,
        source_filter=source_filter,
        query=query,
        project_filter=project_filter,
    )


@mcp.tool(
    name="get_token_stats",
    title="Get Token Stats",
    description="App-only tool for refreshing local token usage statistics, project attribution, and global session search.",
    meta=APP_ONLY_META,
    structured_output=True,
)
def get_token_stats(
    range: str = "7d",
    sort_by: str = "recent",
    selected_date: str | None = None,
    source_filter: str = "antigravity",
    query: str = "",
    project_filter: str = "",
) -> dict[str, Any]:
    return STORE.build_report(
        range_key=range,
        sort_by=sort_by,
        selected_date=selected_date,
        source_filter=source_filter,
        query=query,
        project_filter=project_filter,
    )


@mcp.tool(
    name="get_session_card",
    title="Get Session Card",
    description="App-only tool to fetch a session's Task Archive Card: user prompts timeline, edited/created files list, and subagent rollup.",
    meta=APP_ONLY_META,
    structured_output=True,
)
def get_session_card(session_id: str) -> dict[str, Any]:
    return STORE.get_session_card(session_id=session_id)


if __name__ == "__main__":
    mcp.run(transport="stdio")
