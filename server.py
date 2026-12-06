#!/usr/bin/env python3
"""FrameFlow v0.2.0 — standalone local video workflow. Python standard library only."""
import argparse
import copy
from contextlib import contextmanager
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
import fcntl
import getpass
import hashlib
import importlib.util
import io
import json
import math
import mimetypes
import os
from pathlib import Path
import re
import shutil
import sqlite3
import struct
import subprocess
import sys
import threading
import time
import wave
import traceback
import urllib.request
import uuid
import webbrowser
import zipfile
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, unquote, urlparse

ROOT = Path(__file__).resolve().parent
DATA = Path(os.environ.get("FRAMEFLOW_DATA_DIR", str(ROOT / "data"))).resolve()
APP_VERSION = "0.2.0"
SCHEMA_VERSION = "2"
LOCK = threading.RLock()
CONFIG_PATH = ROOT / "config.local.json"
WORKER = None
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
try:
    from providers import build as build_provider
    from worker import Worker
except ImportError:
    build_provider = None
    Worker = None
STAGES = ["brief", "script", "storyboard", "assets", "assembly", "review"]
STAGE_NAMES = ["任务书", "脚本定稿", "分镜确认", "素材采用", "剪辑交接", "成片审核"]
NO_REV_ACTIONS = {"batch", "job_status", "candidate", "job_text_result",
                  "archive_candidate", "restore_candidate"}
ROLES = [
    {"id": "writer", "name": "策划 / 编剧", "kind": "text", "provider": "待选择", "model": "", "mode": "manual", "seed": False, "notes": "产出选题、脚本和旁白；定稿后再进入分镜。"},
    {"id": "storyboard", "name": "分镜 / 提示词", "kind": "text", "provider": "待选择", "model": "", "mode": "manual", "seed": False, "notes": "将脚本拆成镜头，输出画面、运镜、时长和参考要求。"},
    {"id": "image", "name": "关键帧 / 角色图", "kind": "image", "provider": "待选择", "model": "", "mode": "manual", "seed": True, "notes": "按角色参考和镜头要求生成图片候选。"},
    {"id": "video", "name": "动态镜头", "kind": "video", "provider": "待选择", "model": "", "mode": "manual", "seed": True, "notes": "基于关键帧生成镜头视频；同一批只改变随机种子。"},
    {"id": "voice", "name": "配音 / 旁白", "kind": "audio", "provider": "待选择", "model": "", "mode": "manual", "seed": False, "notes": "按句配音，用真实音频时长校正镜头。"},
    {"id": "reviewer", "name": "视觉预检", "kind": "review", "provider": "待选择", "model": "", "mode": "manual", "seed": False, "notes": "检查角色一致性、动作和画面问题；人工决定最终采用。"},
]
MIME_BY_EXT = {
    ".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".webp": "image/webp",
    ".mp4": "video/mp4", ".mov": "video/quicktime", ".mp3": "audio/mpeg",
    ".wav": "audio/wav", ".m4a": "audio/mp4",
}
QUICKTIME_ATOMS = (b"ftyp", b"moov", b"wide", b"mdat", b"free")
ISO_AUDIO_BRANDS = (b"M4A ", b"M4B ")


def media_kind(ext, raw):
    """Classify by extension plus the ISO/QuickTime brand; never trust the name alone.

    A brand code is only meaningful when the box type at offset 4 is `ftyp`.
    `.m4a` must be an ISO base-media file; a renamed audio-only `.mp4/.mov`
    is classified as audio and rejected at every upload entry point.
    """
    if ext in (".png", ".jpg", ".jpeg", ".webp"):
        return "image"
    if ext == ".m4a":
        return "audio" if raw[4:8] == b"ftyp" else None
    if ext in (".mp3", ".wav"):
        return "audio"
    if ext in (".mp4", ".mov"):
        if raw[4:8] == b"ftyp" and raw[8:12].startswith(ISO_AUDIO_BRANDS):
            return "audio"
        return "video"
    return None


def _jpeg_size(data):
    i = 2
    while i + 9 < len(data):
        if data[i] != 0xFF:
            i += 1
            continue
        marker = data[i + 1]
        if marker in (0xC0, 0xC1, 0xC2, 0xC3, 0xC5, 0xC6, 0xC7,
                      0xC9, 0xCA, 0xCB, 0xCD, 0xCE, 0xCF):
            height, width = struct.unpack(">HH", data[i + 5:i + 9])
            return width, height
        if marker in (0xD8, 0xD9) or 0xD0 <= marker <= 0xD7:
            i += 2
            continue
        length = struct.unpack(">H", data[i + 2:i + 4])[0]
        if length < 2:
            break
        i += 2 + length
    return None, None


def _mp4_duration(data):
    pos = data.find(b"mvhd")
    if pos < 0 or pos + 20 > len(data):
        return None
    version = data[pos + 4]
    try:
        if version == 1:
            timescale = struct.unpack(">I", data[pos + 24:pos + 28])[0]
            duration = struct.unpack(">Q", data[pos + 28:pos + 36])[0]
        else:
            timescale = struct.unpack(">I", data[pos + 16:pos + 20])[0]
            duration = struct.unpack(">I", data[pos + 20:pos + 24])[0]
        return duration / timescale if timescale else None
    except struct.error:
        return None


def probe_media(path, mime, ext):
    """Best-effort metadata: ffprobe when present, standard-library fallback otherwise."""
    info = {"duration_sec": None, "width": None, "height": None}
    ffprobe = shutil.which("ffprobe")
    if ffprobe:
        try:
            result = subprocess.run(
                [ffprobe, "-v", "error", "-print_format", "json",
                 "-show_format", "-show_streams", str(path)],
                capture_output=True, text=True, timeout=15, check=False)
            if result.returncode == 0:
                parsed = json.loads(result.stdout)
                duration = parsed.get("format", {}).get("duration")
                if duration:
                    info["duration_sec"] = round(float(duration), 3)
                for stream in parsed.get("streams", []):
                    if stream.get("width") and stream.get("height"):
                        info["width"], info["height"] = int(stream["width"]), int(stream["height"])
                        break
                return info
        except (OSError, subprocess.SubprocessError, ValueError, json.JSONDecodeError):
            pass
    try:
        data = path.read_bytes()
    except OSError:
        return info
    if ext == ".png" and data.startswith(b"\x89PNG\r\n\x1a\n") and len(data) >= 24:
        info["width"], info["height"] = struct.unpack(">II", data[16:24])
    elif ext in (".jpg", ".jpeg"):
        info["width"], info["height"] = _jpeg_size(data)
    elif ext == ".webp" and data[:4] == b"RIFF":
        chunk = data[12:16]
        if chunk == b"VP8X" and len(data) >= 30:
            info["width"] = 1 + int.from_bytes(data[24:27], "little")
            info["height"] = 1 + int.from_bytes(data[27:30], "little")
        elif chunk == b"VP8 " and len(data) >= 30:
            info["width"] = int.from_bytes(data[26:28], "little") & 0x3FFF
            info["height"] = int.from_bytes(data[28:30], "little") & 0x3FFF
    elif ext == ".wav":
        try:
            with wave.open(str(path), "rb") as wav:
                info["duration_sec"] = round(wav.getnframes() / wav.getframerate(), 3)
        except (wave.Error, EOFError, ZeroDivisionError):
            pass
    elif ext in (".mp4", ".mov", ".m4a"):
        info["duration_sec"] = _mp4_duration(data)
    return info


def uid(prefix):
    return prefix + "_" + uuid.uuid4().hex[:12]


def now():
    return time.strftime("%Y-%m-%d %H:%M:%S")


def load_config():
    if not CONFIG_PATH.is_file():
        return {}
    try:
        return json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as error:
        raise RuntimeError(f"config.local.json 无法读取：{error}")


def provider_for(name):
    if build_provider is None:
        raise RuntimeError("供应商适配器未安装")
    providers = load_config().get("providers", {})
    if name not in providers:
        raise RuntimeError(f"未配置供应商：{name}")
    provider = build_provider(providers[name].get("type", name), providers[name])
    provider.data_dir = DATA
    return provider


def load_queue_jobs(statuses):
    placeholders = ",".join("?" for _ in statuses)
    with LOCK:
        with connect() as db:
            rows = db.execute(f"SELECT project_id, document FROM jobs WHERE status IN ({placeholders})", statuses).fetchall()
        jobs = []
        for project_id, document in rows:
            job = json.loads(document)
            job["project_id"] = project_id
            jobs.append(job)
        return jobs


def update_queue_job(job):
    """Update one queue row under the same lock used by page edits.

    Older worker snapshots must never erase an asset/result already committed by
    the completion callback.
    """
    with LOCK:
        with connect() as db:
            row = db.execute("SELECT document FROM jobs WHERE id=?", (job["id"],)).fetchone()
            if row:
                existing = json.loads(row[0])
                if job.get("asset_id") is None and existing.get("asset_id"):
                    job["asset_id"] = existing["asset_id"]
                if job.get("result_text") is None and existing.get("result_text"):
                    job["result_text"] = existing["result_text"]
            query = ("UPDATE jobs SET status=?, provider_task_id=?, request_id=?, attempts=?, "
                     "actual_cost_cents=?, cost_status=?, updated_at=?, document=? WHERE id=?")
            db.execute(query, (job.get("status"), job.get("provider_task_id"), job.get("request_id") or job["id"],
                               int(job.get("attempts", 0)), job.get("actual_cost_cents"),
                               job.get("cost_status", "estimated"), job.get("updated_at") or now(),
                               json.dumps(job, ensure_ascii=False), job["id"]))


def ingest_worker_result(job, result):
    content = result.get("content")
    if content is None:
        return job
    ext = result.get("ext", ".bin")
    mime = result.get("mime", "application/octet-stream")
    with LOCK:
        project = load_project(job["project_id"]) if "project_id" in job else None
        if project is None:
            return job
        target_job = next((item for item in project["jobs"] if item["id"] == job["id"]), None)
        shot = next((item for item in project["shots"] if item["id"] == job.get("shot_id")), None)
        if not target_job or not shot:
            return job
        asset_id = uid("asset")
        file_name = asset_id + ext
        path = DATA / "media" / file_name
        path.write_bytes(content)
        asset = {"id": asset_id, "name": f"api-{asset_id}{ext}", "file": file_name, "mime": mime,
                 "bytes": len(content), "sha256": hashlib.sha256(content).hexdigest(),
                 "created_at": now(), "job_id": job["id"], "source": "api", "rating": 0, "notes": ""}
        asset.update(probe_media(path, mime, ext))
        shot.setdefault("candidates", []).append(asset)
        target_job.update(status="completed", asset_id=asset_id, provider_task_id=job.get("provider_task_id"),
                          cost_status=job.get("cost_status", "unknown"), updated_at=now())
        save_project(project, bump_rev=False)
        return target_job


def finalize_rendered(project, rendered_path):
    """Publish a rendered MP4 as the new final and bind it to the current cut."""
    ext = Path(rendered_path).suffix or ".mp4"
    asset_id = uid("asset")
    target = DATA / "media" / (asset_id + ext)
    os.replace(rendered_path, target)
    content_hash = hashlib.sha256(target.read_bytes()).hexdigest()
    asset = {"id": asset_id, "name": f"本地渲染{ext}", "file": target.name, "mime": "video/mp4",
             "bytes": target.stat().st_size, "sha256": content_hash, "created_at": now(),
             "job_id": None, "source": "ffmpeg_local", "rating": 0, "notes": ""}
    asset.update(probe_media(target, "video/mp4", ext))
    if project.get("final_asset"):
        project.setdefault("final_history", []).append(project["final_asset"])
    project["final_asset"] = asset
    invalidate(project, "assembly")
    asset["binding"] = cut_manifest(project, asset)
    save_project(project)
    return project


def runtime_log(message):
    """Runtime-only log under gitignored logs/; never writes to the tracked AI ledger."""
    logs = ROOT / "logs"
    if not logs.exists():
        logs.mkdir()
    with (logs / "runtime-assets.log").open("a", encoding="utf-8") as handle:
        handle.write(f"{now()} {message}\n")


@contextmanager
def connect():
    db = sqlite3.connect(DATA / "frameflow.sqlite3", timeout=15)
    db.execute("PRAGMA journal_mode=WAL")
    db.execute("PRAGMA busy_timeout=5000")
    db.execute("PRAGMA foreign_keys=ON")
    try:
        with db:
            yield db
    finally:
        db.close()


@contextmanager
def server_lock(path=None, port=None):
    """One process per data directory; the OS releases the lock if the process dies."""
    lock_path = Path(path) if path else DATA / ".server.lock"
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    handle = lock_path.open("a+")
    try:
        try:
            fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise RuntimeError(f"已有 FrameFlow 服务占用数据目录：{DATA}")
        handle.seek(0)
        handle.truncate()
        handle.write(f"pid={os.getpid()} port={port if port is not None else ''}\n")
        handle.flush()
        yield
    finally:
        try:
            fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
        except OSError:
            pass
        handle.close()


def running_instance(port):
    """Only reuse a live FrameFlow instance that owns this exact data directory."""
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/health", timeout=1) as r:
            data = json.loads(r.read())
        if data.get("app") != "frameflow" or data.get("ok") is not True:
            return False
        return Path(data.get("data_dir", "")).resolve() == DATA
    except Exception:
        return False


def new_shot(index, title="新镜头", visual="", narration="", duration=5):
    return {"id": uid("shot"), "title": title, "visual": visual, "narration": narration,
            "duration": duration, "prompt": visual, "prompt_source_visual": visual,
            "camera": "固定镜头", "notes": "",
            "selected": None, "slots": {"keyframe": None, "clip": None, "voice": None},
            "archived": False, "candidates": []}


def write_setting(key, value):
    with connect() as db:
        db.execute("INSERT INTO settings VALUES (?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                   (key, value))


def load_default_roles():
    try:
        with connect() as db:
            row = db.execute("SELECT value FROM settings WHERE key='default_roles'").fetchone()
        if row:
            roles = json.loads(row[0])
            if isinstance(roles, list) and len(roles) == len(ROLES):
                return roles
    except (sqlite3.Error, ValueError, TypeError):
        pass
    return copy.deepcopy(ROLES)


def normalize_project(p):
    p.setdefault("reference_assets", [])
    p.setdefault("bgm_asset_id", None)
    p.setdefault("bgm_asset", None)
    p.setdefault("archived_at", None)
    for shot in p.get("shots", []):
        shot.setdefault("archived", False)
        shot.setdefault("slots", {"keyframe": None, "clip": None, "voice": None})
        for key in ("keyframe", "clip", "voice"):
            shot["slots"].setdefault(key, None)
        if shot.get("selected"):
            asset = next((a for a in shot.get("candidates", []) if a["id"] == shot["selected"]), None)
            if asset:
                if asset.get("mime", "").startswith("image/"):
                    shot["slots"]["keyframe"] = shot["selected"]
                elif asset.get("mime", "").startswith("video/"):
                    shot["slots"]["clip"] = shot["selected"]
        shot["selected"] = shot["slots"].get("clip") or shot["slots"].get("keyframe")
        if "prompt_source_visual" not in shot:
            shot["prompt_source_visual"] = shot.get("visual") if shot.get("prompt") else None
    for asset in p.get("reference_assets", []):
        asset.setdefault("slot", "reference")
    return p


def new_project(name, demo=False):
    p = {"id": uid("project"), "name": name, "demo": demo, "created_at": now(),
         "updated_at": now(), "rev": 1, "brief": {"topic": "", "audience": "", "style": "", "style_anchor": "", "ratio": "9:16", "duration": 30, "budget": 50},
         "script": "", "shots": [], "jobs": [], "roles": load_default_roles(),
         "reference_assets": [], "bgm_asset_id": None, "bgm_asset": None, "archived_at": None,
         "approvals": {}, "review": {"notes": "", "checks": {}},
         "final_asset": None, "cut_revision": 0, "events": []}
    if demo:
        p["brief"].update(topic="把一杯咖啡的清晨拍成故事", audience="喜欢慢生活的年轻人", style="自然光 · 暖色 · 细节特写", duration=30)
        rows = [
            ("清晨的第一束光", "晨光穿过窗帘，落在安静的咖啡桌上。", "慢一点，给清晨留一点空白。", "缓慢推进"),
            ("磨豆的声音", "手转动磨豆机，咖啡豆的细节特写。", "从一颗豆子开始，唤醒感官。", "微距固定"),
            ("热水与蒸汽", "水壶倾斜，热水缓慢注入滤杯，蒸汽升起。", "让温度和时间，慢慢相遇。", "侧面特写"),
            ("一滴一滴", "琥珀色咖啡滴入玻璃分享壶，光线通透。", "有些美好，值得等一等。", "固定特写"),
            ("捧起杯子", "双手捧起白色陶瓷杯，窗外树影晃动。", "握住一点温暖，也握住此刻。", "轻微拉远"),
            ("今天，从这里开始", "杯子放在桌面，留出字幕空间。", "今天，从一杯认真做的咖啡开始。", "缓慢拉远"),
        ]
        for i, (title, visual, narration, camera) in enumerate(rows):
            shot = new_shot(i, title, visual, narration)
            shot["camera"] = camera
            p["shots"].append(shot)
        p["script"] = "\n".join(s["narration"] for s in p["shots"])
    return p


def event(p, message):
    p["events"].insert(0, {"time": now(), "message": message})
    p["events"] = p["events"][:200]


def core_doc(p):
    """Project document without per-task/per-asset rows (schema 2 owners)."""
    core = copy.deepcopy(p)
    core["jobs"] = []
    core["reference_assets"] = []
    core["bgm_asset"] = None
    for shot in core.get("shots", []):
        shot["candidates"] = []
    return core


def project_summary(p):
    return {
        "id": p["id"], "name": p.get("name", ""), "demo": bool(p.get("demo")),
        "updated_at": p.get("updated_at", ""), "rev": p.get("rev", 1), "brief": p.get("brief", {}),
        "shot_count": len(active_shots(p)), "job_count": len(p.get("jobs", [])),
        "has_final": bool(p.get("final_asset")), "binding_valid": binding_valid(p),
        "archived_at": p.get("archived_at"), "approvals": p.get("approvals", {}),
    }


def job_row(project_id, job):
    return (job["id"], project_id, job.get("batch_id"), job.get("shot_id"), job.get("kind"),
            job.get("status"), job.get("provider_task_id"), job.get("request_id") or job["id"],
            int(job.get("attempts") or 0), job_cents(job), job.get("actual_cost_cents"),
            job.get("cost_status", "estimated"), job.get("updated_at") or job.get("created_at"),
            json.dumps(job, ensure_ascii=False))


def asset_row(project_id, shot_id, asset):
    return (asset["id"], project_id, shot_id, asset.get("slot", "candidate"), asset.get("sha256"),
            asset.get("bytes"), asset.get("duration_sec"), asset.get("width"), asset.get("height"),
            asset.get("created_at"), json.dumps(asset, ensure_ascii=False))


def create_schema(db):
    db.execute("CREATE TABLE IF NOT EXISTS projects ("
               "id TEXT PRIMARY KEY, name TEXT NOT NULL, updated_at TEXT NOT NULL, "
               "summary_json TEXT NOT NULL, document TEXT NOT NULL)")
    db.execute("CREATE TABLE IF NOT EXISTS jobs ("
               "id TEXT PRIMARY KEY, project_id TEXT NOT NULL, batch_id TEXT, shot_id TEXT, "
               "kind TEXT, status TEXT, provider_task_id TEXT, request_id TEXT UNIQUE, "
               "attempts INTEGER NOT NULL DEFAULT 0, estimated_cost_cents INTEGER NOT NULL DEFAULT 0, "
               "actual_cost_cents INTEGER, cost_status TEXT, updated_at TEXT, document TEXT NOT NULL)")
    db.execute("CREATE INDEX IF NOT EXISTS jobs_project_status ON jobs(project_id, status)")
    db.execute("CREATE TABLE IF NOT EXISTS assets ("
               "id TEXT PRIMARY KEY, project_id TEXT NOT NULL, shot_id TEXT, slot TEXT, "
               "sha256 TEXT, bytes INTEGER, duration_sec REAL, width INTEGER, height INTEGER, "
               "created_at TEXT, document TEXT NOT NULL)")
    db.execute("CREATE INDEX IF NOT EXISTS assets_project_shot ON assets(project_id, shot_id)")
    db.execute("CREATE TABLE IF NOT EXISTS settings (key TEXT PRIMARY KEY, value TEXT NOT NULL)")


def run_migration_002(db):
    path = ROOT / "migrations" / "002_拆表与全局设置.py"
    spec = importlib.util.spec_from_file_location("frameflow_migration_002", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    backup_root = (ROOT / "backups") if DATA == (ROOT / "data").resolve() else (DATA / "backups")
    result = module.migrate(db, DATA, backup_root)
    if DATA == (ROOT / "data").resolve():
        runtime_log(f"schema1->2 projects={result['projects']} backup={result['backup']}")
    return result


def init_db():
    if not DATA.exists():
        DATA.mkdir(parents=True)
    if not (DATA / "media").exists():
        (DATA / "media").mkdir()
    with connect() as db:
        db.execute("CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT NOT NULL)")
        version = db.execute("SELECT value FROM meta WHERE key='schema_version'").fetchone()
        if version is None:
            columns = [row[1] for row in db.execute("PRAGMA table_info(projects)").fetchall()]
            if columns and "summary_json" not in columns:
                db.execute("INSERT INTO meta VALUES ('schema_version','1')")
                version = ("1",)
        if version is None:
            create_schema(db)
            p = new_project("一杯咖啡的清晨", True)
            event(p, "已载入示例项目；仅含脚本和分镜，没有 AI 生成素材。")
            db.execute("INSERT INTO projects VALUES (?,?,?,?,?)",
                       (p["id"], p["name"], p["updated_at"],
                        json.dumps(project_summary(p), ensure_ascii=False),
                        json.dumps(core_doc(p), ensure_ascii=False)))
            db.execute("INSERT INTO meta VALUES ('initialized','1')")
            db.execute("INSERT INTO meta VALUES ('schema_version',?)", (SCHEMA_VERSION,))
        elif version[0] == "1":
            run_migration_002(db)
        elif version[0] == SCHEMA_VERSION:
            create_schema(db)
        else:
            raise RuntimeError(f"数据库版本 {version[0]} 高于当前程序支持的 {SCHEMA_VERSION}，请使用对应版本程序")


def load_project(pid):
    with connect() as db:
        row = db.execute("SELECT document FROM projects WHERE id=?", (pid,)).fetchone()
        if not row:
            raise ValueError("项目不存在")
        p = json.loads(row[0])
        version = db.execute("SELECT value FROM meta WHERE key='schema_version'").fetchone()
        if version and version[0] == SCHEMA_VERSION:
            p["jobs"] = [json.loads(item[0]) for item in db.execute(
                "SELECT document FROM jobs WHERE project_id=? ORDER BY updated_at, id", (pid,))]
            by_shot = {}
            p["reference_assets"] = []
            for shot_id, document in db.execute(
                    "SELECT shot_id, document FROM assets WHERE project_id=? ORDER BY created_at, id", (pid,)):
                asset = json.loads(document)
                if shot_id:
                    by_shot.setdefault(shot_id, []).append(asset)
                elif asset.get("slot") == "reference":
                    p["reference_assets"].append(asset)
                elif asset.get("slot") == "bgm":
                    p["bgm_asset"] = asset
                    p["bgm_asset_id"] = asset["id"]
            for shot in p.get("shots", []):
                shot["candidates"] = by_shot.get(shot["id"], [])
            normalize_project(p)
    return p


def save_project(p, bump_rev=True):
    """Persist project edits without replacing the live queue table.

    Jobs are append/update-only: unchanged rows are not touched, and rows absent
    from a stale page snapshot are deliberately left in place for the next load.
    """
    with LOCK:
        if bump_rev:
            p["updated_at"] = now()
            p["rev"] += 1
        core = core_doc(p)
        summary = project_summary(p)
        with connect() as db:
            changed = db.execute(
                "UPDATE projects SET name=?, updated_at=?, summary_json=?, document=? WHERE id=?",
                (p.get("name", ""), p.get("updated_at", ""),
                 json.dumps(summary, ensure_ascii=False), json.dumps(core, ensure_ascii=False), p["id"]))
            if changed.rowcount == 0:
                db.execute("INSERT INTO projects VALUES (?,?,?,?,?)",
                           (p["id"], p.get("name", ""), p.get("updated_at", ""),
                            json.dumps(summary, ensure_ascii=False), json.dumps(core, ensure_ascii=False)))

            existing = {row[0]: json.loads(row[1]) for row in db.execute(
                "SELECT id, document FROM jobs WHERE project_id=?", (p["id"],))}
            for original in p.get("jobs", []):
                job = copy.deepcopy(original)
                old = existing.get(job["id"])
                if old:
                    # A stale manual page must not reset an API task that the
                    # worker has already queued/submitted/running.
                    if (job.get("execution") == "api" and job.get("status") in ("waiting_external", "queued")
                            and old.get("status") in ("queued", "submitting", "running", "unknown_submit")):
                        for key in ("status", "provider_task_id", "request_id", "attempts",
                                    "actual_cost_cents", "cost_status", "updated_at", "error"):
                            job[key] = old.get(key)
                    if job.get("asset_id") is None and old.get("asset_id"):
                        job["asset_id"] = old["asset_id"]
                    if job.get("result_text") is None and old.get("result_text"):
                        job["result_text"] = old["result_text"]
                    if old == job:
                        continue
                    db.execute(
                        "UPDATE jobs SET batch_id=?, shot_id=?, kind=?, status=?, provider_task_id=?, "
                        "request_id=?, attempts=?, estimated_cost_cents=?, actual_cost_cents=?, "
                        "cost_status=?, updated_at=?, document=? WHERE id=?",
                        (job.get("batch_id"), job.get("shot_id"), job.get("kind"), job.get("status"),
                         job.get("provider_task_id"), job.get("request_id") or job["id"],
                         int(job.get("attempts") or 0), job_cents(job), job.get("actual_cost_cents"),
                         job.get("cost_status", "estimated"), job.get("updated_at") or job.get("created_at"),
                         json.dumps(job, ensure_ascii=False), job["id"]))
                else:
                    db.execute("INSERT INTO jobs VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                               job_row(p["id"], job))
            summary["job_count"] = db.execute(
                "SELECT COUNT(*) FROM jobs WHERE project_id=?", (p["id"],)).fetchone()[0]
            db.execute("UPDATE projects SET summary_json=? WHERE id=?",
                       (json.dumps(summary, ensure_ascii=False), p["id"]))

            db.execute("DELETE FROM assets WHERE project_id=?", (p["id"],))
            for shot in p.get("shots", []):
                for asset in shot.get("candidates", []):
                    db.execute("INSERT INTO assets VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                               asset_row(p["id"], shot["id"], asset))
            for asset in p.get("reference_assets", []):
                asset["slot"] = "reference"
                db.execute("INSERT INTO assets VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                           asset_row(p["id"], None, asset))
            if p.get("bgm_asset"):
                p["bgm_asset"]["slot"] = "bgm"
                p["bgm_asset_id"] = p["bgm_asset"]["id"]
                db.execute("INSERT INTO assets VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                           asset_row(p["id"], None, p["bgm_asset"]))


def invalidate(p, stage):
    idx = STAGES.index(stage)
    for key in STAGES[idx:]:
        p["approvals"].pop(key, None)
    if idx <= STAGES.index("assembly"):
        # Any upstream edit changes the cut inputs: bump cut_revision so an
        # already imported final can never match the new production state.
        p["cut_revision"] = int(p.get("cut_revision", 0)) + 1
        p.setdefault("review", {"notes": "", "checks": {}})["checks"] = {}
        p["approvals"].pop("review", None)


def find_asset(p, asset_id):
    for shot in p.get("shots", []):
        for asset in shot.get("candidates", []):
            if asset["id"] == asset_id:
                return shot, asset
    for asset in p.get("reference_assets", []):
        if asset["id"] == asset_id:
            return None, asset
    if (p.get("bgm_asset") or {}).get("id") == asset_id:
        return None, p["bgm_asset"]
    return None, None


def asset_slot(asset):
    mime = asset.get("mime", "")
    if mime.startswith("image/"):
        return "keyframe"
    if mime.startswith("video/"):
        return "clip"
    if mime.startswith("audio/"):
        return "voice"
    return None


def text(v, limit=20000):
    if not isinstance(v, str) or len(v) > limit:
        raise ValueError("文字格式或长度不正确")
    return v.strip()


def number(v, low, high):
    if isinstance(v, bool):
        raise ValueError("请输入有效数字")
    try:
        n = float(v)
    except (ValueError, TypeError):
        raise ValueError("请输入有效数字")
    if not math.isfinite(n):
        raise ValueError("请输入有效数字")
    if not low <= n <= high:
        raise ValueError(f"数值应在 {low} 至 {high} 之间")
    return n


def integer(v, low, high, label="数值"):
    """Strict integer input: booleans, fractions and out-of-range values are rejected."""
    if isinstance(v, bool):
        raise ValueError(f"{label}必须是整数")
    if isinstance(v, int):
        n = v
    elif isinstance(v, float):
        if not math.isfinite(v) or not v.is_integer():
            raise ValueError(f"{label}必须是整数")
        n = int(v)
    elif isinstance(v, str) and re.fullmatch(r"[+-]?\d+", v.strip()):
        n = int(v.strip())
    else:
        raise ValueError(f"{label}必须是整数")
    if not low <= n <= high:
        raise ValueError(f"{label}应在 {low} 至 {high} 之间")
    return n


def money_cents(v, low, high, label="金额"):
    """Parse money into integer cents with Decimal, avoiding binary float drift."""
    if isinstance(v, bool) or v is None:
        raise ValueError(f"{label}不正确")
    try:
        d = Decimal(str(v))
    except (InvalidOperation, ValueError):
        raise ValueError(f"{label}不正确")
    if not d.is_finite():
        raise ValueError(f"{label}不正确")
    cents = int((d * 100).quantize(Decimal("1"), rounding=ROUND_HALF_UP))
    if not low <= cents <= high:
        raise ValueError(f"{label}应在 {low/100:g} 至 {high/100:g} 元之间")
    return cents


def budget_cents(p):
    """Authoritative budget in cents; legacy float budgets are converted read-only."""
    c = p["brief"].get("budget_cents")
    if isinstance(c, int) and not isinstance(c, bool):
        return c
    try:
        return int((Decimal(str(p["brief"].get("budget", 0))) * 100).quantize(Decimal("1"), rounding=ROUND_HALF_UP))
    except (InvalidOperation, ValueError):
        return 0


def job_cents(job):
    c = job.get("estimated_cost_cents")
    if isinstance(c, int) and not isinstance(c, bool):
        return c
    try:
        return int((Decimal(str(job.get("estimated_cost", 0))) * 100).quantize(Decimal("1"), rounding=ROUND_HALF_UP))
    except (InvalidOperation, ValueError):
        return 0


def cost_summary(jobs, day=None):
    totals = {"confirmed": 0, "unknown": 0, "estimated": 0}
    for job in jobs:
        if job.get("status") == "cancelled":
            continue
        if day and not str(job.get("created_at", "")).startswith(day):
            continue
        state = job.get("cost_status", "estimated")
        estimated = job_cents(job)
        if state == "confirmed" and isinstance(job.get("actual_cost_cents"), int):
            totals["confirmed"] += job["actual_cost_cents"]
        elif state == "unknown":
            totals["unknown"] += estimated
        else:
            totals["estimated"] += estimated
    totals["used"] = totals["confirmed"] + totals["unknown"] + totals["estimated"]
    return totals


def daily_budget_summary(day=None):
    day = day or now()[:10]
    with LOCK:
        with connect() as db:
            jobs = [json.loads(row[0]) for row in db.execute("SELECT document FROM jobs")]
    limits = load_config().get("limits", {})
    limit = int(limits.get("daily_budget_cents", 0) or 0)
    totals = cost_summary(jobs, day)
    totals.update({"day": day, "limit": limit,
                   "remaining": max(0, limit - totals["used"]) if limit else None})
    return totals


def active_shots(p):
    return [shot for shot in p.get("shots", []) if not shot.get("archived")]


def shot_slots(shot):
    slots = shot.setdefault("slots", {"keyframe": None, "clip": None, "voice": None})
    slots.setdefault("keyframe", None)
    slots.setdefault("clip", None)
    slots.setdefault("voice", None)
    return slots


def cut_manifest(p, asset):
    """Bind a final cut to shot order, multi-track slots, BGM and durations."""
    shots = []
    for i, s in enumerate(active_shots(p)):
        slots = shot_slots(s)
        rows = {}
        for key, asset_id in slots.items():
            found = next((c for c in s.get("candidates", []) if c["id"] == asset_id), None)
            rows[key] = {"asset_id": asset_id, "sha256": found["sha256"] if found else None}
        shots.append({"index": i, "shot_id": s["id"], "duration": round(float(s["duration"]), 3),
                      "slots": rows, "asset_id": slots.get("clip") or slots.get("keyframe")})
    bgm = p.get("bgm_asset") or {}
    return {"version": 2, "cut_revision": int(p.get("cut_revision", 0)),
            "final_asset_id": asset["id"], "final_sha256": asset["sha256"],
            "bgm_asset_id": bgm.get("id"), "bgm_sha256": bgm.get("sha256"),
            "total_duration": round(sum(float(s["duration"]) for s in active_shots(p)), 3),
            "shots": shots}


def binding_valid(p):
    asset = p.get("final_asset")
    binding = (asset or {}).get("binding")
    if not asset or not binding:
        return False
    if binding.get("final_asset_id") != asset["id"] or binding.get("final_sha256") != asset["sha256"]:
        return False
    current = cut_manifest(p, asset)
    return (binding.get("cut_revision") == current["cut_revision"]
            and binding.get("shots") == current["shots"]
            and abs(float(binding.get("total_duration", -1)) - current["total_duration"]) < 1e-6)


def present(p):
    """Project payload plus derived flags; never persisted back into the document."""
    out = copy.deepcopy(p)
    for shot in out.get("shots", []):
        shot["prompt_stale"] = bool(
            shot.get("prompt")
            and shot.get("prompt_source_visual")
            and shot["prompt_source_visual"] != shot.get("visual")
        )
        for asset in shot.get("candidates", []):
            job = next((j for j in out.get("jobs", []) if j["id"] == asset.get("job_id")), None)
            if not job:
                continue
            params = job.get("parameters") or {}
            if job.get("kind") == "audio":
                asset["stale"] = job.get("prompt") != shot.get("narration")
            else:
                asset["stale"] = bool(
                    params.get("visual") != shot.get("visual")
                    or params.get("duration") != shot.get("duration")
                    or params.get("camera") != shot.get("camera")
                )
    out["binding_valid"] = binding_valid(p)
    out["cost_summary"] = cost_summary(out.get("jobs", []))
    return out


def find_shot(p, sid):
    shot = next((s for s in p["shots"] if s["id"] == sid), None)
    if not shot:
        raise ValueError("镜头不存在")
    return shot


def ready(p, stage):
    if stage == "brief":
        return bool(p["brief"]["topic"].strip()), "请先填写视频主题"
    if stage == "script":
        return bool(p["script"].strip()), "请先填写脚本"
    if stage == "storyboard":
        shots = active_shots(p)
        return bool(shots) and all(s["visual"].strip() for s in shots), "请为每个启用镜头填写画面描述"
    if stage == "assets":
        shots = active_shots(p)
        return bool(shots) and all(s.get("selected") for s in shots), "请为每个启用镜头采用一份图片或视频素材"
    if stage == "assembly":
        return bool(p.get("final_asset")), "请先导入或渲染成片"
    if not p.get("final_asset"):
        return False, "请先导入或渲染成片"
    if not binding_valid(p):
        return False, "当前成片与分镜、采用素材或时长不一致，请重新导入或渲染"
    checks = p["review"]["checks"]
    return all(checks.get(k) for k in ["picture", "audio", "rights", "spec"]), "请完成四项人工审核"


def storyboard_result_rows(job):
    """Parse and validate every returned row; never silently zip-drop extras."""
    raw = (job.get("result_text") or "").strip()
    if not raw:
        raise ValueError("分镜结果为空")
    try:
        parsed = json.loads(raw)
    except json.JSONDecodeError:
        parsed = [{"narration": line.strip()} for line in raw.splitlines() if line.strip()]
    rows = parsed.get("shots") if isinstance(parsed, dict) else parsed
    if not isinstance(rows, list) or not rows:
        raise ValueError("分镜结果必须是非空 JSON 数组或按行文本")
    if len(rows) > 100:
        raise ValueError("分镜结果最多100个镜头")
    normalized = []
    for index, row in enumerate(rows, 1):
        if not isinstance(row, dict):
            raise ValueError(f"第 {index} 条分镜结果必须是 JSON 对象")
        item = {}
        for key in ("title", "visual", "narration", "camera", "prompt"):
            if key in row:
                if not isinstance(row[key], str):
                    raise ValueError(f"第 {index} 条分镜的 {key} 必须是文字")
                item[key] = row[key].strip()
        if "duration" in row:
            item["duration"] = number(row["duration"], 0.5, 600)
        normalized.append(item)
    return normalized


def preview_text_result(p, body):
    job = next((j for j in p["jobs"] if j["id"] == body.get("job_id")), None)
    if not job or job.get("kind") != "text" or not job.get("result_text"):
        raise ValueError("该任务没有可预览的文本结果")
    if job.get("role_id") == "writer":
        return {"kind": "writer", "script": job["result_text"], "action": "replace_script"}
    if job.get("role_id") != "storyboard":
        raise ValueError("只有编剧/分镜结果可预览")
    rows = storyboard_result_rows(job)
    shots = active_shots(p)
    preview = []
    for index, row in enumerate(rows):
        target = shots[index] if index < len(shots) else None
        before = {}
        if target:
            before = {key: target.get(key) for key in
                      ("title", "visual", "narration", "duration", "camera", "prompt")}
        preview.append({"index": index + 1,
                        "action": "update" if target else "append",
                        "shot_id": target["id"] if target else None,
                        "before": before, "after": row})
    return {"kind": "storyboard", "rows": preview,
            "update_count": min(len(rows), len(shots)),
            "append_count": max(0, len(rows) - len(shots))}


def mutate(p, action, body):
    if action == "brief":
        p["name"] = text(body.get("name", p["name"]), 100) or "未命名项目"
        b = body["brief"]
        before = {k: p["brief"].get(k) for k in ["topic", "audience", "style", "style_anchor", "ratio", "duration"]}
        for k in ["topic", "audience", "style", "style_anchor"]:
            p["brief"][k] = text(b.get(k, ""), 5000)
        if b.get("ratio") not in ["9:16", "16:9", "1:1"]:
            raise ValueError("画幅不支持")
        b_cents = money_cents(b.get("budget"), 0, 10000000, "预算")
        p["brief"].update(ratio=b["ratio"], duration=number(b.get("duration"), 1, 3600),
                          budget=b_cents / 100, budget_cents=b_cents)
        if any(p["brief"].get(k) != before[k] for k in before):
            invalidate(p, "brief")
            event(p, "任务书内容已变化，下游确认状态已重置。")
        else:
            event(p, "项目名称或预算已更新，制作确认与成片绑定保持不变。")
    elif action == "script":
        p["script"] = text(body.get("script", ""), 100000)
        invalidate(p, "script")
        event(p, "脚本已更新，请检查已有分镜是否需要同步。")
    elif action == "split_script":
        if p["shots"]:
            raise ValueError("已有分镜，请手动增改以保留采用关系")
        lines = [s.strip() for s in p["script"].splitlines() if s.strip()]
        if not lines:
            raise ValueError("请先填写脚本，每行对应一个镜头")
        if len(lines) > 100:
            raise ValueError("每个项目最多100个镜头")
        duration = round(max(0.5, p["brief"]["duration"] / len(lines)), 2)
        p["shots"] = [new_shot(i, f"镜头 {i+1:02d}", "", line, duration) for i, line in enumerate(lines)]
        invalidate(p, "storyboard")
        event(p, "按脚本非空行建立分镜草稿；需人工补充画面描述。")
    elif action == "add_shot":
        if len(p["shots"]) >= 100:
            raise ValueError("每个项目最多100个镜头")
        p["shots"].append(new_shot(len(p["shots"])))
        invalidate(p, "storyboard")
        event(p, "新增镜头")
    elif action == "shot":
        shot = find_shot(p, body["shot_id"])
        for k in ["title", "visual", "narration", "prompt", "camera", "notes"]:
            shot[k] = text(body.get(k, shot[k]), 20000)
        shot["duration"] = number(body.get("duration", shot["duration"]), 0.5, 600)
        invalidate(p, "storyboard")
        event(p, f"更新镜头：{shot['title']}。已有候选保留，请核对与新描述的一致性。")
    elif action == "move_shot":
        idx = next((i for i, s in enumerate(p["shots"]) if s["id"] == body["shot_id"]), -1)
        target = idx + (1 if body.get("direction") == "down" else -1)
        if idx < 0 or target < 0 or target >= len(p["shots"]):
            raise ValueError("镜头无法继续移动")
        p["shots"][idx], p["shots"][target] = p["shots"][target], p["shots"][idx]
        invalidate(p, "storyboard")
        event(p, "调整镜头顺序")
    elif action == "role":
        role = next((r for r in p["roles"] if r["id"] == body["role_id"]), None)
        if not role:
            raise ValueError("模型岗位不存在")
        for k in ["provider", "model", "notes"]:
            role[k] = text(body.get(k, ""), 5000)
        role["seed"] = bool(body.get("seed"))
        if body.get("mode") in ("manual", "api"):
            role["mode"] = body["mode"]
        event(p, f"更新模型岗位：{role['name']}（{'API 自动执行' if role.get('mode') == 'api' else '外部手动执行'}）")
    elif action == "batch":
        role = next((r for r in p["roles"] if r["id"] == body.get("role_id")), None)
        if not role or role["kind"] not in ["image", "video", "audio", "text", "review"]:
            raise ValueError("请选择图片、视频、配音、文本或预检岗位")
        if not role["model"].strip():
            raise ValueError("请先在模型岗位填写模型名称")
        kind = role["kind"]
        unit_cents = money_cents(body.get("unit_cost", 0), 0, 1000000, "单个任务预估费用")
        reserved = sum(job_cents(j) for j in p["jobs"] if j["status"] != "cancelled")
        batch = uid("batch")
        api_mode = role.get("mode") == "api"
        if api_mode:
            if body.get("confirm_paid") is not True:
                raise ValueError("API 执行需要先确认预计付费金额")
            limits = load_config().get("limits", {})
            daily_limit = int(limits.get("daily_budget_cents", 0))
            today = now()[:10]
            spent = daily_budget_summary(today)["used"]
            planned = len(body.get("shot_ids", [])) * int(body.get("count", 1)) * unit_cents if kind in ("image", "video", "audio") else unit_cents
            if daily_limit and spent + planned > daily_limit:
                raise ValueError("超过 config.local.json 的全库跨项目单日预算上限")
        job_status = "queued" if api_mode else "waiting_external"
        execution = "api" if api_mode else "manual"
        if kind in ["image", "video", "audio"]:
            ids = body.get("shot_ids", [])
            if not isinstance(ids, list) or not ids or len(ids) != len(set(ids)):
                raise ValueError("请选择不重复的镜头")
            if kind == "audio":
                count = integer(body.get("count", 1), 1, 8, "每镜头候选数")
                if count != 1:
                    raise ValueError("配音任务每次只建立1条")
                base = 42
            else:
                count = integer(body.get("count"), 1, 8, "每镜头候选数")
                base = integer(body.get("seed", 42), 0, 2147483640, "起始种子")
            if len(ids) * count > 100:
                raise ValueError("单批最多100个候选任务")
            if reserved + len(ids) * count * unit_cents > budget_cents(p):
                raise ValueError("预计累计成本超过任务书预算，请减少候选或调整预算")
            for sid in ids:
                shot = find_shot(p, sid)
                if kind == "audio":
                    narration = shot["narration"].strip()
                    if not narration:
                        raise ValueError(f"镜头「{shot['title']}」没有旁白，无法建立配音任务")
                    prompt, reference, parameters = narration, None, {}
                else:
                    prompt = shot["prompt"] or shot["visual"]
                    slots = shot_slots(shot)
                    reference = slots.get("keyframe") if kind == "video" else None
                    parameters = {
                        "ratio": p["brief"]["ratio"], "duration": shot["duration"],
                        "camera": shot["camera"], "visual": shot["visual"],
                        "style": p["brief"].get("style", ""),
                        "style_anchor": p["brief"].get("style_anchor", ""),
                        "reference_assets": [
                            {"id": a["id"], "sha256": a.get("sha256")}
                            for a in p.get("reference_assets", [])
                        ],
                    }
                for i in range(count):
                    p["jobs"].append({"id": uid("job"), "batch_id": batch, "shot_id": sid,
                        "shot_title": shot["title"], "kind": kind, "role_id": role["id"],
                        "provider": role["provider"], "model": role["model"], "prompt": prompt,
                        "seed": (base+i) if (role["seed"] and kind != "audio") else None, "status": job_status,
                        "estimated_cost": unit_cents / 100, "estimated_cost_cents": unit_cents,
                        "created_at": now(), "asset_id": None,
                        "reference_asset_id": reference, "parameters": parameters,
                        "execution": execution, "request_id": uid("req") if api_mode else None,
                        "cost_status": "estimated", "error": ""})
            event(p, f"建立外部执行批次，{len(ids)*count} 个任务；未调用模型，费用为人工估计。")
        elif kind == "text":
            if reserved + unit_cents > budget_cents(p):
                raise ValueError("预计累计成本超过任务书预算，请减少候选或调整预算")
            brief = copy.deepcopy(p["brief"])
            if role["id"] == "writer":
                prompt = f"根据任务书撰写一条 {p['brief']['duration']} 秒、{p['brief']['ratio']} 画幅的视频脚本，按镜头分行输出旁白。"
                parameters = {"brief": brief,
                              "output_format": {"type": "script_lines", "fields": ["narration"], "line_rule": "每行一个镜头，保持顺序"},
                              "acceptance": ["旁白口语化且可朗读", "每行对应一个可拍摄镜头", "总时长与任务书一致", "不添加无法实现的动作"]}
                title = "全片脚本"
            else:
                if not p["script"].strip():
                    raise ValueError("请先完成脚本，再建立分镜任务")
                prompt = (f"把已定稿脚本拆成 {p['brief']['ratio']} 画幅的镜头清单。"
                          f"视觉风格：{p['brief'].get('style', '')}；固定视觉锚点：{p['brief'].get('style_anchor', '')}。"
                          "只输出一个 JSON 数组，不要 Markdown 代码块或解释。数组每项必须包含 "
                          "title、visual、narration、duration、camera、prompt 字段；duration 为秒数。")
                parameters = {"brief": brief, "script": p["script"],
                              "output_format": {"type": "shot_list", "format": "json_array",
                                                "fields": ["title", "visual", "narration", "duration", "camera", "prompt"]},
                              "acceptance": ["仅输出JSON数组", "镜头顺序与脚本一致", "画面描述具体可执行", "时长合计接近目标时长", "旁白不重复不遗漏"]}
                title = "全片分镜"
            p["jobs"].append({"id": uid("job"), "batch_id": batch, "shot_id": None,
                "shot_title": title, "kind": "text", "role_id": role["id"],
                "provider": role["provider"], "model": role["model"], "prompt": prompt,
                "seed": None, "status": job_status,
                "estimated_cost": unit_cents / 100, "estimated_cost_cents": unit_cents,
                "created_at": now(), "asset_id": None, "reference_asset_id": None,
                "parameters": parameters, "execution": execution,
                "request_id": uid("req") if api_mode else None,
                "cost_status": "estimated", "error": ""})
            event(p, f"建立文本任务：{title}；未调用模型，费用为人工估计。")
        else:
            ids = body.get("shot_ids", [])
            if not isinstance(ids, list) or not ids or len(ids) != len(set(ids)):
                raise ValueError("请选择不重复的镜头")
            shots = [find_shot(p, sid) for sid in ids]
            for shot in shots:
                if not shot["selected"]:
                    raise ValueError(f"镜头「{shot['title']}」尚未采用素材，无法建立预检任务")
            if reserved + len(shots) * unit_cents > budget_cents(p):
                raise ValueError("预计累计成本超过任务书预算，请减少候选或调整预算")
            for shot in shots:
                asset = next((a for a in shot["candidates"] if a["id"] == shot["selected"]), None)
                if not asset:
                    raise ValueError(f"镜头「{shot['title']}」的采用素材不存在")
                p["jobs"].append({"id": uid("job"), "batch_id": batch, "shot_id": shot["id"],
                    "shot_title": shot["title"], "kind": "review", "role_id": role["id"],
                    "provider": role["provider"], "model": role["model"],
                    "prompt": f"对镜头「{shot['title']}」的已采用素材做视觉预检，列出角色一致性、动作、构图和画面缺陷。",
                    "seed": None, "status": job_status,
                    "estimated_cost": unit_cents / 100, "estimated_cost_cents": unit_cents,
                    "created_at": now(), "asset_id": None, "reference_asset_id": asset["id"],
                    "parameters": {"asset_id": asset["id"], "asset_sha256": asset["sha256"],
                                   "asset_file": asset["file"], "asset_mime": asset["mime"],
                                   "visual": shot["visual"], "narration": shot["narration"],
                                   "checks": ["角色一致性", "动作与物理合理性", "构图与画面缺陷", "与分镜描述一致"]},
                    "execution": execution, "request_id": uid("req") if api_mode else None,
                    "cost_status": "estimated", "error": ""})
            event(p, f"建立视觉预检任务，{len(shots)} 个镜头；引用已采用素材，不套用生成参数。")
    elif action == "job_status":
        job = next((j for j in p["jobs"] if j["id"] == body["job_id"]), None)
        if not job or body.get("status") not in ["waiting_external", "failed", "cancelled"]:
            raise ValueError("任务操作不支持")
        if job["asset_id"]:
            raise ValueError("已回填任务不能改状态，请新建补生成批次")
        if job["kind"] in ("text", "review") and job["status"] == "completed" and body["status"] != "completed":
            raise ValueError("文本/预检任务已完成，需重做请新建任务")
        if (job.get("execution") == "api"
                and job.get("status") in ("queued", "submitting", "running", "unknown_submit")
                and body["status"] != "cancelled"):
            raise ValueError("API 队列任务不能重置为待执行，以免重复扣费；如需重做请新建批次")
        if body["status"] == "waiting_external" and job["status"] == "cancelled":
            reserved = sum(job_cents(j) for j in p["jobs"] if j["status"] != "cancelled")
            if reserved + job_cents(job) > budget_cents(p):
                raise ValueError("恢复任务后预计成本超过预算")
        job["status"] = body["status"]
        job["error"] = text(body.get("error", ""), 2000)
        event(p, f"任务 {job['id']} 状态更新为 {job['status']}")
    elif action == "job_text_result":
        job = next((j for j in p["jobs"] if j["id"] == body.get("job_id")), None)
        if not job or job.get("kind") not in ("text", "review"):
            raise ValueError("该任务不接受文本结果")
        job["result_text"] = text(body.get("text", ""), 200000)
        job["status"] = "completed"
        job["updated_at"] = now()
        event(p, f"保存文本结果：{job['shot_title']}")
    elif action == "apply_text_result":
        job = next((j for j in p["jobs"] if j["id"] == body.get("job_id")), None)
        if not job or job.get("kind") != "text" or not job.get("result_text"):
            raise ValueError("该任务没有可应用的文本结果")
        if job.get("role_id") == "writer":
            p["script"] = text(job["result_text"], 100000)
            invalidate(p, "script")
            event(p, "编剧结果已写入脚本")
        elif job.get("role_id") == "storyboard":
            rows = storyboard_result_rows(job)
            shots = active_shots(p)
            original_count = len(shots)
            if original_count + max(0, len(rows) - original_count) > 100:
                raise ValueError("应用后项目镜头数不能超过100个")
            for index, row in enumerate(rows):
                if index < len(shots):
                    shot = shots[index]
                else:
                    shot = new_shot(index, row.get("title") or f"镜头 {index+1:02d}",
                                    row.get("visual", ""), row.get("narration", ""),
                                    row.get("duration", 5))
                    p["shots"].append(shot)
                    shots.append(shot)
                for key in ("title", "visual", "narration", "camera", "prompt"):
                    if key in row:
                        shot[key] = row[key]
                if "duration" in row:
                    shot["duration"] = row["duration"]
                if "prompt" in row:
                    shot["prompt_source_visual"] = shot.get("visual", "")
                elif not shot.get("prompt"):
                    shot["prompt"] = shot.get("visual", "")
                    shot["prompt_source_visual"] = shot.get("visual", "")
            invalidate(p, "storyboard")
            event(p, f"分镜结果已应用 {len(rows)} 条：更新 {min(original_count, len(rows))} 个镜头，"
                     f"新增 {max(0, len(rows) - original_count)} 个镜头，未删除已有素材")
        else:
            raise ValueError("只有编剧/分镜结果可应用")
    elif action == "candidate":
        shot = find_shot(p, body["shot_id"])
        asset = next((a for a in shot["candidates"] if a["id"] == body["asset_id"]), None)
        if not asset:
            raise ValueError("素材不存在")
        asset["rating"] = integer(body.get("rating", 0), 0, 5, "评分")
        asset["notes"] = text(body.get("notes", ""), 5000)
        event(p, "保存候选评分和备注")
    elif action == "select":
        shot = find_shot(p, body["shot_id"])
        asset = next((a for a in shot["candidates"] if a["id"] == body.get("asset_id")), None)
        if not asset:
            raise ValueError("素材不存在")
        if asset.get("archived"):
            raise ValueError("已归档素材不能采用")
        slot = body.get("slot") or asset_slot(asset)
        if slot not in ("keyframe", "clip", "voice"):
            raise ValueError("采用槽位不正确")
        if slot == "keyframe" and not asset["mime"].startswith("image/"):
            raise ValueError("关键帧槽位只能采用图片")
        if slot == "clip" and not asset["mime"].startswith("video/"):
            raise ValueError("视频槽位只能采用视频")
        if slot == "voice" and not asset["mime"].startswith("audio/"):
            raise ValueError("配音槽位只能采用音频")
        slots = shot_slots(shot)
        slots[slot] = asset["id"]
        shot["selected"] = slots.get("clip") or slots.get("keyframe")
        invalidate(p, "assets")
        event(p, f"采用{ {'keyframe': '关键帧', 'clip': '视频', 'voice': '配音'}[slot] }：{shot['title']} / {asset['name']}")
    elif action == "clear_slot":
        shot = find_shot(p, body["shot_id"])
        slot = body.get("slot")
        if slot not in ("keyframe", "clip", "voice"):
            raise ValueError("槽位不正确")
        shot_slots(shot)[slot] = None
        shot["selected"] = shot["slots"].get("clip") or shot["slots"].get("keyframe")
        invalidate(p, "assets")
        event(p, f"取消采用：{shot['title']} / {slot}")
    elif action == "bgm":
        asset_id = body.get("asset_id")
        if asset_id:
            _, asset = find_asset(p, asset_id)
            if not asset or not asset["mime"].startswith("audio/"):
                raise ValueError("BGM 必须是音频素材")
            p["bgm_asset"] = asset
            p["bgm_asset_id"] = asset["id"]
        else:
            p["bgm_asset"] = None
            p["bgm_asset_id"] = None
        invalidate(p, "assembly")
        event(p, "更新背景音乐")
    elif action in ("archive_candidate", "restore_candidate"):
        shot, asset = find_asset(p, body["asset_id"])
        if not asset or shot is None:
            raise ValueError("候选素材不存在")
        if action == "archive_candidate":
            for candidate_shot in p["shots"]:
                if asset["id"] in shot_slots(candidate_shot).values():
                    raise ValueError("被当前槽位采用的素材不能归档，请先取消采用")
            asset["archived"] = True
            event(p, f"归档候选素材：{asset['name']}")
        else:
            asset["archived"] = False
            event(p, f"恢复候选素材：{asset['name']}")
    elif action in ("archive_shot", "restore_shot", "insert_shot", "duplicate_shot"):
        if action == "insert_shot":
            idx = next((i for i, s in enumerate(p["shots"]) if s["id"] == body.get("after_id")), len(p["shots"]) - 1)
            shot = new_shot(idx + 1)
            p["shots"].insert(idx + 1, shot)
            invalidate(p, "storyboard")
            event(p, "在当前镜头后插入新镜头")
        else:
            shot = find_shot(p, body["shot_id"])
            if action == "archive_shot":
                if any(shot_slots(shot).values()):
                    raise ValueError("镜头仍有采用素材，请先取消采用再归档")
                shot["archived"] = True
                event(p, f"归档镜头：{shot['title']}")
            elif action == "restore_shot":
                shot["archived"] = False
                event(p, f"恢复镜头：{shot['title']}")
            else:
                idx = p["shots"].index(shot)
                copied = copy.deepcopy(shot)
                copied.update({"id": uid("shot"), "title": shot["title"] + "（复制）",
                               "candidates": [], "selected": None,
                               "slots": {"keyframe": None, "clip": None, "voice": None},
                               "archived": False})
                p["shots"].insert(idx + 1, copied)
                event(p, f"复制镜头：{shot['title']}")
            invalidate(p, "storyboard")
    elif action in ("archive_project", "restore_project"):
        p["archived_at"] = now() if action == "archive_project" else None
        event(p, "归档项目" if action == "archive_project" else "恢复项目")
    elif action == "build_prompt":
        shot = find_shot(p, body["shot_id"])
        parts = [shot["visual"].strip()]
        if p["brief"].get("style"):
            parts.append("风格：" + p["brief"]["style"].strip())
        if p["brief"].get("style_anchor"):
            parts.append("固定视觉：" + p["brief"]["style_anchor"].strip())
        if shot.get("camera"):
            parts.append("运镜：" + shot["camera"].strip())
        shot["prompt"] = "；".join(part for part in parts if part)
        shot["prompt_source_visual"] = shot["visual"]
        invalidate(p, "storyboard")
        event(p, f"由画面描述重建提示词：{shot['title']}")
    elif action == "align_durations":
        changed = 0
        for shot in active_shots(p):
            voice_id = shot_slots(shot).get("voice")
            asset = next((a for a in shot.get("candidates", []) if a["id"] == voice_id), None)
            if asset and asset.get("duration_sec"):
                target = round(float(asset["duration_sec"]) + 0.3, 2)
                if target > float(shot["duration"]):
                    shot["duration"] = target
                    changed += 1
        invalidate(p, "storyboard")
        event(p, f"按配音时长校正 {changed} 个镜头，并增加 0.3 秒留白")
    elif action == "sync_script":
        lines = [line.strip() for line in p["script"].splitlines() if line.strip()]
        shots = active_shots(p)
        for shot, line in zip(shots, lines):
            shot["narration"] = line
        invalidate(p, "storyboard")
        event(p, f"脚本增量同步 {min(len(lines), len(shots))} 个镜头旁白，未删除镜头")
    elif action == "review":
        valid = binding_valid(p)
        checks = {k: bool(body.get("checks", {}).get(k)) for k in ["picture", "audio", "rights", "spec"]} if valid else {}
        p["review"] = {"notes": text(body.get("notes", ""), 20000), "checks": checks}
        p["approvals"].pop("review", None)
        if valid:
            event(p, "保存成片人工审核记录")
        elif not p.get("final_asset"):
            event(p, "尚未导入成片，仅保存审核意见")
        else:
            event(p, "成片已失效，仅保存审核意见；请重新导入成片")
    elif action == "approve":
        stage = body.get("stage")
        if stage not in STAGES:
            raise ValueError("流程阶段不正确")
        i = STAGES.index(stage)
        if i and not p["approvals"].get(STAGES[i-1]):
            raise ValueError("请先确认上一阶段")
        ok, reason = ready(p, stage)
        if not ok:
            raise ValueError(reason)
        p["approvals"][stage] = now()
        event(p, f"人工确认：{STAGE_NAMES[i]}")
    else:
        raise ValueError("未知操作")


def safe_name(value):
    name = re.sub(r'[\\/:*?"<>|\s]+', "_", (value or "镜头").strip())
    return name[:40] or "镜头"


def adopted_entries(p):
    rows = []
    for index, shot in enumerate(active_shots(p), 1):
        slots = shot_slots(shot)
        orders = [("画面", slots.get("clip") or slots.get("keyframe")), ("配音", slots.get("voice"))]
        for label, asset_id in orders:
            asset = next((a for a in shot.get("candidates", []) if a["id"] == asset_id), None)
            if asset:
                ext = Path(asset["file"]).suffix
                rows.append((f"{index:02d}_{safe_name(shot['title'])}_{label}{ext}", asset))
    if p.get("bgm_asset"):
        asset = p["bgm_asset"]
        rows.append(("00_背景音乐" + Path(asset["file"]).suffix, asset))
    return rows


def all_assets(p):
    a = [a for s in p["shots"] for a in s.get("candidates", [])]
    a.extend(p.get("reference_assets", []))
    if p.get("bgm_asset"):
        a.append(p["bgm_asset"])
    if p.get("final_asset"):
        a.append(p["final_asset"])
    a.extend(p.get("final_history", []))
    return a


def task_package(p):
    """Stable, readable external-execution package with full production context."""
    shot_rows = [{"index": i, "id": s["id"], "title": s["title"], "visual": s["visual"],
                  "narration": s["narration"], "duration": s["duration"], "camera": s["camera"],
                  "prompt": s["prompt"], "selected_asset_id": s["selected"]}
                 for i, s in enumerate(p["shots"])]
    assets = [{"id": a["id"], "name": a["name"], "mime": a["mime"], "bytes": a["bytes"],
               "sha256": a["sha256"], "file": "media/" + a["file"]} for a in all_assets(p)]
    jobs = []
    for job in p["jobs"]:
        item = copy.deepcopy(job)
        inputs = {"brief": "brief", "shot": next((s for s in shot_rows if s["id"] == job.get("shot_id")), None)}
        if job.get("kind") == "text":
            inputs["script"] = p["script"] if job.get("role_id") == "storyboard" else ""
        if job.get("reference_asset_id"):
            inputs["reference_asset"] = next((a for a in assets if a["id"] == job["reference_asset_id"]), None)
        item["inputs"] = inputs
        jobs.append(item)
    return {"format": "frameflow-task-package-v2", "version": 2,
            "project": {"id": p["id"], "name": p["name"], "updated_at": p["updated_at"]},
            "notice": "外部执行；不含密钥；本文件不会自动调用模型。金额为人工预估，不是实际账单。",
            "brief": copy.deepcopy(p["brief"]), "script": p["script"],
            "shots": shot_rows, "assets": assets, "jobs": jobs}


def timeline(p):
    cursor = 0
    rows = []
    for s in active_shots(p):
        slots = shot_slots(s)
        voice = next((a for a in s.get("candidates", []) if a["id"] == slots.get("voice")), None)
        rows.append({"shot_id": s["id"], "title": s["title"], "start": round(cursor, 3),
                     "duration": s["duration"], "asset_id": slots.get("clip") or slots.get("keyframe"),
                     "keyframe_id": slots.get("keyframe"), "clip_id": slots.get("clip"),
                     "voice_id": slots.get("voice"), "voice_duration": (voice or {}).get("duration_sec"),
                     "narration": s["narration"]})
        cursor += s["duration"]
    return rows


def srt(p):
    def stamp(t):
        ms = round(t*1000)
        return f"{ms//3600000:02}:{ms//60000%60:02}:{ms//1000%60:02},{ms%1000:03}"
    rows = [row for row in timeline(p) if (row.get("narration") or "").strip()]
    return "\n\n".join(f"{i+1}\n{stamp(r['start'])} --> {stamp(r['start']+r['duration'])}\n{r['narration'].strip()}"
                       for i, r in enumerate(rows)) + ("\n" if rows else "")


class Handler(BaseHTTPRequestHandler):
    server_version = f"FrameFlow/{APP_VERSION}"

    def log_message(self, fmt, *args):
        # Never log submitted content, headers or query strings.
        print(f"[{now()}] {self.command} {urlparse(self.path).path} {args[1] if len(args)>1 else ''}", flush=True)

    def trusted(self):
        allowed = {f"127.0.0.1:{self.server.server_port}", f"localhost:{self.server.server_port}"}
        host = self.headers.get("Host", "")
        origin = self.headers.get("Origin")
        if host not in allowed or (origin and origin not in {"http://"+x for x in allowed}):
            raise PermissionError("仅允许本机同源访问")

    def send(self, code, payload, mime="application/json; charset=utf-8", extra=None):
        raw = json.dumps(payload, ensure_ascii=False).encode() if isinstance(payload, (dict, list)) else payload
        self.send_response(code)
        self.send_header("Content-Type", mime)
        self.send_header("Content-Length", str(len(raw)))
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Security-Policy", "default-src 'self'; script-src 'self'; style-src 'self'; img-src 'self' blob: data:; media-src 'self' blob:; connect-src 'self'; object-src 'none'; frame-ancestors 'none'")
        for k, v in (extra or {}).items():
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(raw)

    def send_file(self, path, mime, download_name):
        size = path.stat().st_size
        self.send_response(200)
        self.send_header("Content-Type", mime)
        self.send_header("Content-Length", str(size))
        self.send_header("Content-Disposition", f'attachment; filename="{download_name}"')
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        with path.open("rb") as handle:
            while True:
                chunk = handle.read(65536)
                if not chunk:
                    break
                self.wfile.write(chunk)

    def do_GET(self):
        try:
            self.trusted()
            path = unquote(urlparse(self.path).path)
            if path == "/api/health":
                return self.send(200, {"ok": True, "app": "frameflow", "version": APP_VERSION,
                                       "storage": "SQLite", "data_dir": str(DATA), "mode": "local-dual"})
            if path == "/api/settings":
                return self.send(200, {"default_roles": load_default_roles()})
            if path == "/api/providers":
                providers = load_config().get("providers", {})
                return self.send(200, [{"name": name, "type": item.get("type", name),
                                        "model": item.get("model", "")} for name, item in providers.items()])
            if path == "/api/budget":
                return self.send(200, daily_budget_summary())
            if path == "/api/projects":
                show_archived = parse_qs(urlparse(self.path).query).get("archived") == ["1"]
                with connect() as db:
                    items = [json.loads(row[0]) for row in db.execute(
                        "SELECT summary_json FROM projects ORDER BY updated_at DESC")]
                if not show_archived:
                    items = [item for item in items if not item.get("archived_at")]
                return self.send(200, items)
            match = re.fullmatch(r"/api/projects/([a-z0-9_]+)(?:/(export|tasks|subtitles))?", path)
            if match:
                with LOCK:
                    p = load_project(match[1])
                    if match[2] == "tasks":
                        return self.send(200, task_package(p), extra={"Content-Disposition": 'attachment; filename="tasks.json"'})
                    if match[2] == "subtitles":
                        return self.send(200, srt(p).encode(), "text/plain; charset=utf-8", {"Content-Disposition": 'attachment; filename="subtitles-draft.srt"'})
                    if match[2] == "export":
                        export_dir = ROOT / "_tmp"
                        if not export_dir.exists():
                            export_dir.mkdir()
                        zip_path = export_dir / ("export-" + uuid.uuid4().hex + ".zip")
                        try:
                            with zipfile.ZipFile(zip_path, "w", zipfile.ZIP_DEFLATED) as z:
                                z.writestr("project.json", json.dumps({"format": "frameflow-project-v2", "project": p, "timeline": timeline(p)}, ensure_ascii=False, indent=2))
                                z.writestr("tasks.json", json.dumps(task_package(p), ensure_ascii=False, indent=2))
                                z.writestr("subtitles-draft.srt", srt(p))
                                z.writestr("subtitles.srt", srt(p))
                                z.writestr("READ-ME.txt", "FrameFlow 项目交接包\nproject.json 包含全部制作数据、多轨采用关系、任务参数和时间线。\ntasks.json 为 frameflow-task-package-v2。\nmedia/ 保存原始候选及当前成片。\nadopted/ 按镜头序号提供画面、配音与背景音乐，可直接拖入剪辑器。\nsubtitles.srt 依据当前镜头时长生成，配音校时后应重新导出。\n本版本不自动生成或剪辑视频；请在外部剪辑器完成成片后导入审核。\n导出状态：" + ("人工审核已通过" if p["approvals"].get("review") else "草稿，尚未通过完整人工审核") + "\n")
                                for a in all_assets(p):
                                    source = DATA / "media" / a["file"]
                                    if not source.is_file():
                                        raise ValueError("素材文件缺失，无法生成完整交接包：" + a["name"])
                                    z.write(source, "media/" + a["file"])
                                for name, asset in adopted_entries(p):
                                    source = DATA / "media" / asset["file"]
                                    if source.is_file():
                                        z.write(source, "adopted/" + name)
                            self.send_file(zip_path, "application/zip", "frameflow-project.zip")
                        finally:
                            zip_path.unlink(missing_ok=True)
                        return
                    return self.send(200, present(p))
            if path.startswith("/media/"):
                name = path.removeprefix("/media/")
                if not re.fullmatch(r"asset_[a-f0-9]{12}\.(png|jpg|jpeg|webp|mp4|mov|mp3|wav|m4a)", name):
                    raise ValueError("无效素材路径")
                file = DATA / "media" / name
                if not file.is_file():
                    return self.send(404, {"error": "素材不存在"})
                size = file.stat().st_size
                begin, end, status = 0, size-1, 200
                ranged = self.headers.get("Range")
                if ranged:
                    m = re.fullmatch(r"bytes=(\d*)-(\d*)", ranged)
                    if not m or not (m[1] or m[2]):
                        return self.send(416, b"", extra={"Content-Range": f"bytes */{size}"})
                    if not m[1]:
                        begin = max(0, size-int(m[2]))
                    else:
                        begin = int(m[1])
                        end = min(size-1, int(m[2])) if m[2] else size-1
                    if begin > end or begin >= size:
                        return self.send(416, b"", extra={"Content-Range": f"bytes */{size}"})
                    status = 206
                self.send_response(status)
                self.send_header("Content-Type", MIME_BY_EXT.get(Path(name).suffix.lower(), "application/octet-stream"))
                self.send_header("Content-Length", str(end-begin+1))
                self.send_header("Accept-Ranges", "bytes")
                self.send_header("X-Content-Type-Options", "nosniff")
                if status == 206:
                    self.send_header("Content-Range", f"bytes {begin}-{end}/{size}")
                self.end_headers()
                with file.open("rb") as f:
                    f.seek(begin)
                    remaining = end-begin+1
                    while remaining:
                        chunk = f.read(min(65536, remaining))
                        if not chunk:
                            break
                        self.wfile.write(chunk)
                        remaining -= len(chunk)
                return
            static = {"/": "index.html", "/app.js": "app.js", "/style.css": "style.css"}
            if path in static:
                file = ROOT / "web" / static[path]
                return self.send(200, file.read_bytes(), mimetypes.guess_type(file.name)[0] + "; charset=utf-8")
            self.send(404, {"error": "页面不存在"})
        except PermissionError as e:
            self.send(403, {"error": str(e)})
        except (ValueError, KeyError) as e:
            self.send(400, {"error": str(e)})
        except (BrokenPipeError, ConnectionResetError):
            pass
        except Exception:
            traceback.print_exc()
            self.send(500, {"error": "本地服务读取失败，请检查终端和数据目录"})

    def do_POST(self):
        try:
            self.trusted()
            path = urlparse(self.path).path
            length = int(self.headers.get("Content-Length", "0"))
            limit = 100*1024*1024 if path.endswith("/upload") else 1024*1024
            if length <= 0 or length > limit:
                return self.send(413, {"error": "文件或请求过大（素材上限100MB）"})
            if path.endswith("/upload"):
                return self.upload(path, length)
            if self.headers.get_content_type() != "application/json":
                raise ValueError("请求必须为 JSON")
            body = json.loads(self.rfile.read(length))
            render_match = re.fullmatch(r"/api/projects/([a-z0-9_]+)/render", path)
            if render_match:
                # Snapshot and validate under the lock, but never hold the global
                # lock while ffmpeg is running: editing and queue polling must stay responsive.
                with LOCK:
                    p = load_project(render_match[1])
                    if body.get("rev") != p["rev"]:
                        return self.send(409, {"error": "项目已在其他窗口更新，请刷新后重试"})
                    if body.get("confirm_render") is not True:
                        raise ValueError("本地渲染会消耗 CPU 时间，请确认后再开始")
                    snapshot_rev = p["rev"]
                    snapshot_cut = p.get("cut_revision", 0)
                import render as render_module
                output = ROOT / "_tmp" / ("render-" + uuid.uuid4().hex + ".mp4")
                try:
                    result = render_module.render_project(p, DATA, output, load_config().get("limits", {}))
                    if not result.get("ok"):
                        return self.send(503, {"error": result.get("error", "渲染失败")})
                    with LOCK:
                        current = load_project(render_match[1])
                        if current["rev"] != snapshot_rev or current.get("cut_revision", 0) != snapshot_cut:
                            output.unlink(missing_ok=True)
                            return self.send(409, {"error": "渲染期间项目已变化，请刷新后重新渲染"})
                        return self.send(201, present(finalize_rendered(current, output)))
                except ValueError as error:
                    output.unlink(missing_ok=True)
                    return self.send(400, {"error": str(error)})
                except Exception:
                    output.unlink(missing_ok=True)
                    raise
            with LOCK:
                if path == "/api/providers/test":
                    try:
                        result = provider_for(body.get("name", "")).test_connection()
                        return self.send(200, {"ok": bool(result.get("ok")), "message": "连接成功" if result.get("ok") else "连接失败"})
                    except Exception as error:
                        return self.send(400, {"ok": False, "error": str(error)[:300]})
                if path == "/api/settings":
                    roles = body.get("default_roles")
                    if not isinstance(roles, list) or len(roles) != len(ROLES):
                        raise ValueError("默认岗位必须完整包含 6 个岗位")
                    write_setting("default_roles", json.dumps(roles, ensure_ascii=False))
                    return self.send(200, {"default_roles": roles})
                if path == "/api/projects":
                    p = new_project(text(body.get("name", "新视频项目"), 100) or "新视频项目")
                    if body.get("copy_from"):
                        source = load_project(body["copy_from"])
                        p["roles"] = copy.deepcopy(source.get("roles", p["roles"]))
                        p["brief"]["style"] = source.get("brief", {}).get("style", "")
                        p["brief"]["style_anchor"] = source.get("brief", {}).get("style_anchor", "")
                        p["reference_assets"] = copy.deepcopy(source.get("reference_assets", []))
                    event(p, "创建本地项目")
                    save_project(p, bump_rev=False)
                    return self.send(201, present(p))
                m = re.fullmatch(r"/api/projects/([a-z0-9_]+)/([a-z_]+)", path)
                if not m:
                    return self.send(404, {"error": "接口不存在"})
                p = load_project(m[1])
                if body.get("rev") != p["rev"]:
                    return self.send(409, {"error": "项目已在其他窗口更新，请刷新后重试"})
                if m[2] == "preview_text_result":
                    return self.send(200, preview_text_result(p, body))
                mutate(p, m[2], body)
                save_project(p, bump_rev=m[2] not in NO_REV_ACTIONS)
                self.send(200, present(p))
        except PermissionError as e:
            self.send(403, {"error": str(e)})
        except (ValueError, TypeError, KeyError) as e:
            self.send(400, {"error": str(e)})
        except (BrokenPipeError, ConnectionResetError):
            pass
        except Exception:
            traceback.print_exc()
            self.send(500, {"error": "保存失败，请检查磁盘空间和服务终端"})

    def upload(self, path, length):
        m = re.fullmatch(r"/api/projects/([a-z0-9_]+)/upload", path)
        if not m:
            raise ValueError("上传地址错误")
        q = {k: v[0] for k, v in parse_qs(urlparse(self.path).query).items()}
        name = Path(q.get("name", "")).name
        ext = Path(name).suffix.lower()
        mime = MIME_BY_EXT.get(ext, "")
        if not mime:
            raise ValueError("仅支持 PNG/JPG/WebP、MP4/MOV、MP3/WAV/M4A")
        temp = DATA / "media" / (".upload-" + uuid.uuid4().hex + ".part")
        digest = hashlib.sha256()
        header = b""
        try:
            remaining = length
            with temp.open("xb") as handle:
                while remaining:
                    chunk = self.rfile.read(min(65536, remaining))
                    if not chunk:
                        raise ValueError("上传不完整")
                    if not header:
                        header = chunk[:64]
                    handle.write(chunk)
                    digest.update(chunk)
                    remaining -= len(chunk)
                handle.flush()
                os.fsync(handle.fileno())
        except Exception:
            temp.unlink(missing_ok=True)
            raise
        valid = ((ext == ".png" and header.startswith(b"\x89PNG\r\n\x1a\n")) or
                 (ext in [".jpg", ".jpeg"] and header.startswith(b"\xff\xd8\xff")) or
                 (ext == ".webp" and header[:4] == b"RIFF" and header[8:12] == b"WEBP") or
                 (ext == ".wav" and header[:4] == b"RIFF" and header[8:12] == b"WAVE") or
                 (ext == ".mp3" and (header[:3] == b"ID3" or (len(header)>1 and header[0] == 255 and header[1] & 224 == 224))) or
                 (ext in [".mp4", ".mov"] and header[4:8] in QUICKTIME_ATOMS) or
                 (ext == ".m4a" and header[4:8] == b"ftyp"))
        if not valid:
            temp.unlink(missing_ok=True)
            raise ValueError("文件内容与扩展名不匹配，或为暂不支持的编码容器")
        kind = media_kind(ext, header)
        if kind is None:
            temp.unlink(missing_ok=True)
            raise ValueError("文件内容与扩展名不匹配，或为暂不支持的编码容器")
        if kind == "audio" and ext in (".mp4", ".mov"):
            temp.unlink(missing_ok=True)
            raise ValueError("纯音频 MP4/MOV 请使用 .m4a 回填，不能作为候选或成片")
        with LOCK:
            p = load_project(m[1])
            if int(q.get("rev", "-1")) != p["rev"]:
                return self.send(409, {"error": "项目已更新，请刷新后重试上传"})
            upload_target = q.get("target", "candidate")
            final = upload_target == "final"
            reference = upload_target == "reference"
            bgm_target = upload_target == "bgm"
            if upload_target not in ("candidate", "final", "reference", "bgm"):
                raise ValueError("上传目标不支持")
            if final and kind != "video":
                raise ValueError("成片需为带视频轨的 MP4 或 MOV；纯音频容器不能作为成片")
            if reference and kind != "image":
                raise ValueError("角色/场景参考图必须是图片")
            if bgm_target and kind != "audio":
                raise ValueError("BGM 必须是音频")
            shot = None if (final or reference or bgm_target) else find_shot(p, q.get("shot_id"))
            job = None
            if q.get("job_id"):
                job = next((j for j in p["jobs"] if j["id"] == q["job_id"]), None)
                if not job or final or reference or bgm_target or job["shot_id"] != shot["id"] or job["asset_id"] or job["status"] == "cancelled":
                    raise ValueError("任务与镜头不匹配、已回填或已取消")
                expected = {"image": "image", "video": "video", "audio": "audio"}.get(job["kind"])
                if not expected:
                    raise ValueError("该任务类型不支持媒体回填")
                if kind != expected:
                    raise ValueError("回填文件类型与任务岗位不一致")
            aid = uid("asset")
            asset = {"id": aid, "name": name[:200], "file": aid+ext, "mime": mime,
                     "bytes": length, "sha256": digest.hexdigest(), "created_at": now(),
                     "job_id": job["id"] if job else None, "source": "external_manual", "rating": 0, "notes": ""}
            target = DATA / "media" / asset["file"]
            try:
                # The stream is already in a temp file; atomically publish the final name.
                os.replace(temp, target)
                asset.update(probe_media(target, mime, ext))
                try:
                    if final:
                        # Preserve earlier final assets as revision history in project data.
                        if p.get("final_asset"):
                            p.setdefault("final_history", []).append(p["final_asset"])
                        p["final_asset"] = asset
                        invalidate(p, "assembly")
                        asset["binding"] = cut_manifest(p, asset)
                    elif reference:
                        if len(p.get("reference_assets", [])) >= 4:
                            raise ValueError("项目参考图最多 4 张，请先移除旧参考")
                        asset["slot"] = "reference"
                        p.setdefault("reference_assets", []).append(asset)
                        invalidate(p, "brief")
                        event(p, "导入项目参考图")
                    elif bgm_target:
                        asset["slot"] = "bgm"
                        p["bgm_asset"] = asset
                        p["bgm_asset_id"] = asset["id"]
                        invalidate(p, "assembly")
                        event(p, "导入背景音乐")
                    else:
                        shot["candidates"].append(asset)
                        if job:
                            job.update(status="completed", asset_id=aid, updated_at=now())
                    if not reference and not bgm_target:
                        event(p, "导入成片" if final else f"回填候选：{shot['title']} / {name}")
                    save_project(p, bump_rev=final or reference or bgm_target)
                except Exception:
                    # The database did not commit: remove the published file so no orphan remains.
                    target.unlink(missing_ok=True)
                    raise
                if DATA == (ROOT / "data").resolve():
                    # Keep private original filenames out of the Git-tracked ledger.
                    runtime_log(f"asset={asset['id']} project={p['id']} bytes={length} mime={mime}")
                self.send(201, present(p))
            finally:
                temp.unlink(missing_ok=True)


def main():
    parser = argparse.ArgumentParser(description="FrameFlow 独立本地视频工作台")
    parser.add_argument("--port", type=int, default=8765)
    parser.add_argument("--open", action="store_true", help="在系统浏览器中打开工作台")
    parser.add_argument("--set-key", metavar="PROVIDER", help="隐藏输入并把凭据写入 macOS 钥匙串")
    args = parser.parse_args()
    if args.set_key:
        secret_value = getpass.getpass(f"输入 {args.set_key} API Key（不会回显）：")
        if not secret_value.strip():
            print("未输入内容，未写入钥匙串。")
            raise SystemExit(1)
        result = subprocess.run(
            ["/usr/bin/security", "add-generic-password", "-a", "frameflow",
             "-s", args.set_key, "-w", secret_value, "-U"],
            capture_output=True, text=True)
        if result.returncode != 0:
            print("写入钥匙串失败，请检查系统钥匙串权限。")
            raise SystemExit(1)
        print(f"已把 {args.set_key} 凭据写入系统钥匙串；config.local.json 请填写 keychain:frameflow/{args.set_key}。")
        return
    url = f"http://127.0.0.1:{args.port}"

    def open_existing():
        print(f"FrameFlow 已在运行，正在打开 {url} …", flush=True)
        if args.open:
            webbrowser.open(url)

    # Friendly reuse before taking the data-directory lock: a second launch must
    # not fail just because the first instance already owns the database.
    if running_instance(args.port):
        open_existing()
        return

    try:
        with server_lock(port=args.port):
            init_db()
            try:
                server = ThreadingHTTPServer(("127.0.0.1", args.port), Handler)
            except OSError:
                if running_instance(args.port):
                    open_existing()
                    return
                print(f"端口 {args.port} 已被占用且不是 FrameFlow；请关闭占用程序或使用 --port 8766。"
                      "同一数据目录只允许一个 FrameFlow 进程。")
                raise SystemExit(1)
            print(f"FrameFlow v{APP_VERSION}  {url}\n本地数据：{DATA}\n按 Ctrl+C 停止。手动 / API 双模；未配置凭据不会调用云端。", flush=True)
            if args.open:
                webbrowser.open(url)
            global WORKER
            if Worker is not None:
                WORKER = Worker(load_queue_jobs, update_queue_job, provider_for,
                                on_completed=ingest_worker_result)
                WORKER.start()
            try:
                server.serve_forever()
            except KeyboardInterrupt:
                print("\n已停止，项目数据已保留。")
            finally:
                if WORKER:
                    WORKER.stop()
                server.server_close()
    except RuntimeError as error:
        print(str(error))
        if running_instance(args.port):
            open_existing()
        raise SystemExit(1)


if __name__ == "__main__":
    main()
