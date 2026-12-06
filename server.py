#!/usr/bin/env python3
"""FrameFlow v0.3.3 — standalone local video workflow. Python standard library only."""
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
APP_VERSION = "0.3.3"
SCHEMA_VERSION = "2"
LOCK = threading.RLock()
CONFIG_PATH = ROOT / "config.local.json"
WORKER = None
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
try:
    from providers import build as build_provider
    from providers.base import (
        PreSubmitError,
        ProviderError,
        detect_media_format,
        is_local_or_lan_host,
        redact_secret_text,
        secret,
    )
    from worker import Worker
except ImportError:
    build_provider = None
    PreSubmitError = RuntimeError
    ProviderError = RuntimeError
    Worker = None

    def is_local_or_lan_host(host):
        return host in ("127.0.0.1", "localhost", "::1")

    def redact_secret_text(message):
        return str(message)[:500]

    def detect_media_format(content, content_type="", default_ext=".bin", default_mime="application/octet-stream"):
        return default_ext, default_mime

    def secret(ref):
        return ""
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
    ffprobe = None
    try:
        import render as render_module
        ffprobe = render_module.find_binary("ffprobe", load_config().get("limits", {}))
    except Exception:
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


def validate_model_endpoint(endpoint, access, protocol="openai_compat", allow_placeholder=False):
    if access not in ("local", "remote"):
        raise ValueError("模型接入类型必须是本地或远程")
    if protocol == "macos_say":
        if access != "local":
            raise ValueError("macOS 系统语音只能设置为本地模型")
        return ""
    value = text(endpoint, 2000).rstrip("/")
    check_value = value.replace("{task_id}", "task_id") if allow_placeholder else value
    parsed = urlparse(check_value)
    if parsed.scheme not in ("http", "https") or not parsed.hostname:
        raise ValueError("服务地址必须是完整的 http/https URL")
    if parsed.username or parsed.password or parsed.query or parsed.fragment:
        raise ValueError("服务地址不能包含账号、密码、查询参数或片段")
    if access == "local" and not is_local_or_lan_host(parsed.hostname):
        raise ValueError("本地模型仅支持 127.0.0.1/localhost 或局域网私有地址（如 192.168.x.x）")
    if access == "remote" and parsed.scheme != "https":
        raise ValueError("远程 API 必须使用 HTTPS，防止凭据明文传输")
    return value


def validate_poll_placeholder(url):
    if not url:
        return ""
    stripped = url.replace("{task_id}", "")
    if "{task_id}" not in url or "{" in stripped or "}" in stripped:
        raise ValueError("轮询地址必须包含 {task_id} 占位符，且不能含其他花括号占位符")
    return url


def validate_extra_headers(raw):
    if raw is None or raw == "":
        return {}
    if not isinstance(raw, dict):
        raise ValueError("自定义请求头必须是 JSON 对象（键值均为字符串）")
    if len(raw) > 8:
        raise ValueError("自定义请求头最多配置 8 项")
    forbidden = {"host", "content-length", "authorization", "transfer-encoding", "connection", "cookie"}
    cleaned = {}
    for k, v in raw.items():
        if not isinstance(k, str) or not isinstance(v, str):
            raise ValueError("自定义请求头的键和值必须均为字符串")
        name = k.strip()
        val = v.strip()
        if not re.fullmatch(r"[A-Za-z0-9-]{1,64}", name):
            raise ValueError(f"自定义请求头名称不合法：{name}")
        if name.lower() in forbidden:
            raise ValueError(f"不允许通过自定义请求头覆盖受保护字段：{name}")
        if len(val) > 500 or "\r" in val or "\n" in val:
            raise ValueError(f"自定义请求头 {name} 的值过长或包含非法换行")
        cleaned[name] = val
    return cleaned


def model_capabilities(protocol):
    table = {
        "openai_compat": ["text", "image", "audio", "review"],
        "cloud_media": ["image", "video", "audio"],
        "macos_say": ["audio"],
    }
    if protocol not in table:
        raise ValueError("不支持的模型协议；仅支持 openai_compat、cloud_media 或 macos_say")
    return list(table[protocol])


def keychain_ref(model_id):
    return "keychain:" + model_id + "/frameflow"


def validate_model_key_format(value):
    if not isinstance(value, str) or not value.strip():
        raise ValueError("API Key 不能为空")
    if len(value) > 8192 or "\n" in value or "\r" in value:
        raise ValueError("API Key 格式不正确")
    return value.strip()


def write_model_key(model_id, value):
    validate_model_key_format(value)
    result = subprocess.run(
        ["/usr/bin/security", "add-generic-password", "-a", model_id,
         "-s", "frameflow", "-U", "-w", value],
        capture_output=True, text=True, check=False)
    if result.returncode != 0:
        raise RuntimeError("写入系统钥匙串失败，请检查钥匙串权限；配置未保存")


def delete_model_key(model_id):
    subprocess.run(
        ["/usr/bin/security", "delete-generic-password", "-a", model_id, "-s", "frameflow"],
        capture_output=True, text=True, check=False)


def model_key_ready(model):
    if model.get("protocol") == "macos_say":
        return True
    ref = model.get("key_ref", "")
    if not ref and model.get("access") == "local":
        return True
    return bool(secret(ref))


def public_model(model):
    item = copy.deepcopy(model)
    ref = model.get("key_ref", "")
    item.pop("key_ref", None)
    item["auth_mode"] = "keychain" if ref.startswith("keychain:") else "env" if ref.startswith("env:") else "none"
    if ref.startswith("env:"):
        item["env_var"] = ref[4:]
    item["key_ready"] = model_key_ready(model)
    item["connection_label"] = {"connected": "最近测试成功", "failed": "最近测试失败",
                                "untested": "未测试"}.get(model.get("connection_status", "untested"), "未测试")
    return item


def load_models(include_archived=False):
    try:
        with connect() as db:
            row = db.execute("SELECT value FROM settings WHERE key='model_library'").fetchone()
        models = json.loads(row[0]) if row else []
        if not isinstance(models, list):
            raise ValueError("模型库格式损坏")
    except (sqlite3.Error, ValueError, TypeError):
        models = []
    return [m for m in models if include_archived or not m.get("archived_at")]


def save_models(models):
    write_setting("model_library", json.dumps(models, ensure_ascii=False))


def load_model_defaults():
    try:
        with connect() as db:
            row = db.execute("SELECT value FROM settings WHERE key='model_defaults'").fetchone()
        defaults = json.loads(row[0]) if row else {}
        return defaults if isinstance(defaults, dict) else {}
    except (sqlite3.Error, ValueError, TypeError):
        return {}


def model_references(model_id):
    references = []
    with connect() as db:
        projects = [json.loads(row[0]) for row in db.execute("SELECT document FROM projects")]
        jobs = [json.loads(row[0]) for row in db.execute("SELECT document FROM jobs")]
        default_row = db.execute("SELECT value FROM settings WHERE key='default_roles'").fetchone()
    for project in projects:
        for role in project.get("roles", []):
            if role.get("model_id") == model_id:
                references.append("岗位：" + role.get("name", role.get("id", "")))
    if default_row:
        try:
            for role in json.loads(default_row[0]):
                if isinstance(role, dict) and role.get("model_id") == model_id:
                    references.append("默认岗位：" + role.get("name", role.get("id", "")))
        except (ValueError, TypeError):
            pass
    for job in jobs:
        if job.get("model_id") == model_id and job.get("status") not in ("completed", "failed", "cancelled"):
            references.append("未终结任务：" + job["id"])
    return references


def apply_model_defaults(roles):
    defaults = load_model_defaults()
    for role in roles:
        model_id = defaults.get(role["id"])
        if not model_id:
            continue
        model = find_model(model_id)
        if model and model.get("enabled") and role.get("kind") in model.get("capabilities", []):
            role.update(model_id=model_id, provider=model["provider_name"], model=model["model"])
    return roles


def find_model(model_id, models=None, include_archived=False):
    return next((m for m in (models if models is not None else load_models(True))
                 if m["id"] == model_id and (include_archived or not m.get("archived_at"))), None)


def validate_model_payload(body, existing=None, model_id=None, has_new_key=False):
    access = body.get("access", (existing or {}).get("access", "remote"))
    protocol = body.get("protocol", (existing or {}).get("protocol", "openai_compat"))
    capabilities = model_capabilities(protocol)
    requested = body.get("capabilities", (existing or {}).get("capabilities", capabilities))
    if not isinstance(requested, list) or not requested or len(requested) != len(set(requested)):
        raise ValueError("模型能力必须是不重复的非空列表")
    if any(kind not in capabilities for kind in requested):
        raise ValueError("所选能力超出当前协议支持范围")
    resolved_id = model_id or (existing or {}).get("id") or uid("model")
    provider_name = text(body.get("provider_name", (existing or {}).get("provider_name", "")), 100)
    model_name = text(body.get("model", (existing or {}).get("model", "")), 200)
    name = text(body.get("name", (existing or {}).get("name", "")), 100)
    if protocol == "macos_say":
        access = "local"
        provider_name = provider_name or "macOS 系统语音"
        model_name = model_name or "Tingting"
        name = name or f"macOS 语音 · {model_name}"
        endpoint = ""
    else:
        endpoint = validate_model_endpoint(body.get("endpoint", (existing or {}).get("endpoint", "")), access, protocol)
    model = {
        "id": resolved_id,
        "name": name,
        "provider_name": provider_name,
        "access": access,
        "protocol": protocol,
        "endpoint": endpoint,
        "model": model_name,
        "capabilities": requested,
        "category": text(body.get("category", (existing or {}).get("category", "通用")), 50) or "通用",
        "notes": text(body.get("notes", (existing or {}).get("notes", "")), 5000),
        "enabled": bool(body.get("enabled", (existing or {}).get("enabled", True))),
        "created_at": (existing or {}).get("created_at", now()),
        "updated_at": now(), "archived_at": (existing or {}).get("archived_at"),
        "connection_status": (existing or {}).get("connection_status", "untested"),
        "last_tested_at": (existing or {}).get("last_tested_at"),
        "last_error": (existing or {}).get("last_error", ""),
        "key_ref": "" if protocol == "macos_say" else (existing or {}).get("key_ref", ""),
    }
    if protocol == "cloud_media":
        poll_raw = text(body.get("poll_endpoint", (existing or {}).get("poll_endpoint", "")), 2000)
        poll_endpoint = validate_poll_placeholder(
            validate_model_endpoint(poll_raw, access, protocol, allow_placeholder=True)
        ) if poll_raw else ""
        if "video" in requested and not poll_endpoint:
            raise ValueError("异步视频模型必须填写轮询地址（如 https://.../tasks/{task_id}）")
        health_raw = text(body.get("health_endpoint", (existing or {}).get("health_endpoint", "")), 2000)
        health_endpoint = validate_model_endpoint(health_raw, access, protocol) if health_raw else ""
        extra_headers = validate_extra_headers(body.get("extra_headers", (existing or {}).get("extra_headers", {})))
        model.update({
            "poll_endpoint": poll_endpoint,
            "health_endpoint": health_endpoint,
            "task_id_path": text(body.get("task_id_path", (existing or {}).get("task_id_path", "id")), 200) or "id",
            "status_path": text(body.get("status_path", (existing or {}).get("status_path", "status")), 200) or "status",
            "result_url_path": text(body.get("result_url_path", (existing or {}).get("result_url_path", "url")), 200) or "url",
            "reference_field": text(body.get("reference_field", (existing or {}).get("reference_field", "reference_image")), 100) or "reference_image",
            "extra_headers": extra_headers,
        })
    if not model["name"] or not model["model"] or not model["provider_name"]:
        raise ValueError("模型名称、供应商/平台和模型 ID 均为必填")
    ref = body.get("key_ref")
    if ref is not None and protocol != "macos_say":
        ref = text(ref, 500)
        if ref and (not ref.startswith(("keychain:", "env:")) or not ref.split(":", 1)[1]):
            raise ValueError("凭据引用必须以 keychain: 或 env: 开头")
        model["key_ref"] = ref
    if model["access"] == "remote":
        if not has_new_key and not model["key_ref"]:
            raise ValueError("远程模型需要输入 API Key 或填写 keychain:/env: 凭据引用")
        if model["key_ref"].startswith("keychain:") and not has_new_key and not secret(model["key_ref"]):
            raise ValueError("未在系统钥匙串找到对应凭据，请直接输入 API Key 或先执行 --set-key")
        if model["key_ref"].startswith("keychain:") and model["endpoint"].startswith("http:"):
            raise ValueError("远程 HTTP 不得携带凭据")
    params = body.get("request_params", (existing or {}).get("request_params", {}))
    allowed = {"temperature", "max_tokens", "max_completion_tokens", "response_format",
               "size", "voice", "speed", "aspect_ratio", "resolution", "duration"}
    if not isinstance(params, dict) or any(k not in allowed for k in params):
        raise ValueError("请求参数仅支持预定义的生成参数")
    model["request_params"] = params
    reset_keys = ("endpoint", "model", "key_ref", "protocol", "poll_endpoint",
                  "health_endpoint", "task_id_path", "status_path", "result_url_path", "reference_field", "extra_headers")
    if has_new_key or (existing and any(model.get(k) != existing.get(k) for k in reset_keys)):
        model.update(connection_status="untested", last_tested_at=None, last_error="")
    return model


def model_config(model):
    protocol = model.get("protocol", "openai_compat")
    if protocol == "macos_say":
        return {"voice": model["model"], "model": model["model"]}
    cfg = {"endpoint": model.get("endpoint", ""), "model": model["model"],
           "key_ref": model.get("key_ref", ""), "request_params": model.get("request_params", {})}
    if protocol == "cloud_media":
        cfg.update({
            "submit_endpoint": model.get("endpoint", ""),
            "image_endpoint": model.get("endpoint", ""),
            "video_endpoint": model.get("endpoint", ""),
            "tts_endpoint": model.get("endpoint", ""),
            "poll_endpoint": model.get("poll_endpoint", ""),
            "health_endpoint": model.get("health_endpoint", ""),
            "task_id_path": model.get("task_id_path", "id"),
            "status_path": model.get("status_path", "status"),
            "result_url_path": model.get("result_url_path", "url"),
            "reference_field": model.get("reference_field", "reference_image"),
            "extra_headers": model.get("extra_headers", {}),
        })
    return cfg


def test_model(model):
    provider = build_provider(model["protocol"], model_config(model))
    provider.data_dir = DATA
    if model["protocol"] == "openai_compat":
        result = provider.test_connection(verify_model=True)
    else:
        result = provider.test_connection()
    if not result.get("ok"):
        raise ProviderError("服务可访问，但模型连接测试未通过")
    return {"ok": True, "message": result.get("message") or "连接成功", "models": result.get("models", [])}


def provider_for(name):
    if build_provider is None:
        raise PreSubmitError("供应商适配器未安装")
    providers = load_config().get("providers", {})
    if name not in providers:
        raise PreSubmitError(f"未配置供应商：{name}")
    provider = build_provider(providers[name].get("type", name), providers[name])
    provider.data_dir = DATA
    return provider


def provider_for_job(job):
    snapshot = job.get("provider_snapshot") or {}
    if snapshot:
        protocol = snapshot.get("protocol", "openai_compat")
        config = {k: v for k, v in snapshot.items() if k not in ("protocol", "access", "provider_name")}
        provider = build_provider(protocol, config)
        provider.data_dir = DATA
        return provider
    model_id = job.get("model_id")
    if model_id:
        model = find_model(model_id)
        if not model or not model.get("enabled"):
            raise PreSubmitError("任务绑定的模型已删除或停用；历史任务不能静默切换到其他模型")
        provider = build_provider(model["protocol"], model_config(model))
        provider.data_dir = DATA
        return provider
    return provider_for(job.get("provider"))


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
    if not isinstance(content, (bytes, bytearray)) or not content:
        raise ProviderError("模型返回空媒体内容")
    if len(content) > 100 * 1024 * 1024:
        raise ProviderError("模型返回媒体超过 100MB 上限")
    ext, mime = detect_media_format(
        content, result.get("mime", ""), result.get("ext", ".bin"), result.get("mime", "application/octet-stream"))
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
        temp = DATA / "media" / (".api-" + uuid.uuid4().hex + ".part")
        try:
            with temp.open("xb") as handle:
                handle.write(content)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(temp, path)
            asset = {"id": asset_id, "name": f"api-{asset_id}{ext}", "file": file_name, "mime": mime,
                     "bytes": len(content), "sha256": hashlib.sha256(content).hexdigest(),
                     "created_at": now(), "job_id": job["id"], "source": "api", "rating": 0, "notes": ""}
            asset.update(probe_media(path, mime, ext))
            shot.setdefault("candidates", []).append(asset)
            target_job.update(status="completed", asset_id=asset_id, provider_task_id=job.get("provider_task_id"),
                              attempts=int(job.get("attempts", target_job.get("attempts", 0)) or 0),
                              actual_cost_cents=job.get("actual_cost_cents"),
                              cost_status=job.get("cost_status", "unknown"), updated_at=now())
            save_project(project, bump_rev=False)
            if DATA == (ROOT / "data").resolve():
                runtime_log(f"asset={asset['id']} project={project['id']} bytes={len(content)} mime={mime} source=api")
            return target_job
        except Exception:
            temp.unlink(missing_ok=True)
            path.unlink(missing_ok=True)
            raise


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
                return apply_model_defaults(roles)
    except (sqlite3.Error, ValueError, TypeError):
        pass
    return apply_model_defaults(copy.deepcopy(ROLES))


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

            active_bgm_id = (p.get("bgm_asset") or {}).get("id")
            if not active_bgm_id:
                db.execute("DELETE FROM assets WHERE project_id=? AND slot='bgm'", (p["id"],))
            else:
                db.execute("DELETE FROM assets WHERE project_id=? AND slot='bgm' AND id!=?",
                           (p["id"], active_bgm_id))
            active_ref_ids = [a["id"] for a in p.get("reference_assets", [])]
            if not active_ref_ids:
                db.execute("DELETE FROM assets WHERE project_id=? AND slot='reference'", (p["id"],))
            else:
                ref_placeholders = ",".join("?" for _ in active_ref_ids)
                db.execute(
                    f"DELETE FROM assets WHERE project_id=? AND slot='reference' AND id NOT IN ({ref_placeholders})",
                    (p["id"], *active_ref_ids),
                )
            upsert_asset = (
                "INSERT INTO assets VALUES (?,?,?,?,?,?,?,?,?,?,?) "
                "ON CONFLICT(id) DO UPDATE SET shot_id=excluded.shot_id, slot=excluded.slot, "
                "sha256=excluded.sha256, bytes=excluded.bytes, duration_sec=excluded.duration_sec, "
                "width=excluded.width, height=excluded.height, created_at=excluded.created_at, "
                "document=excluded.document"
            )
            for shot in p.get("shots", []):
                for asset in shot.get("candidates", []):
                    db.execute(upsert_asset, asset_row(p["id"], shot["id"], asset))
            for asset in p.get("reference_assets", []):
                asset["slot"] = "reference"
                db.execute(upsert_asset, asset_row(p["id"], None, asset))
            if p.get("bgm_asset"):
                p["bgm_asset"]["slot"] = "bgm"
                p["bgm_asset_id"] = p["bgm_asset"]["id"]
                db.execute(upsert_asset, asset_row(p["id"], None, p["bgm_asset"]))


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
    for job in out.get("jobs", []):
        if job.get("provider_snapshot"):
            snapshot = job["provider_snapshot"]
            ready = bool(snapshot.get("key_ref")) or snapshot.get("access") == "local"
            snapshot.pop("key_ref", None)
            snapshot["key_ready"] = ready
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
    cleaned = re.sub(r"<think>[\s\S]*?</think>", "", raw, flags=re.IGNORECASE).strip()
    fence = re.fullmatch(r"```(?:json)?\s*([\s\S]*?)\s*```", cleaned, flags=re.IGNORECASE)
    if fence:
        cleaned = fence.group(1).strip()
    else:
        embedded = re.search(r"```json\s*([\s\S]*?)\s*```", cleaned, flags=re.IGNORECASE)
        if embedded:
            cleaned = embedded.group(1).strip()
    if not cleaned:
        raise ValueError("分镜结果为空")
    try:
        parsed = json.loads(cleaned)
    except json.JSONDecodeError:
        if cleaned.startswith(("[", "{")) or "```" in cleaned:
            raise ValueError("分镜结果疑似 JSON 但格式不完整，请先修正为合法 JSON 数组后再预览或应用")
        parsed = [{"narration": line.strip()} for line in cleaned.splitlines() if line.strip()]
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
        if body.get("model_id"):
            model = find_model(body["model_id"])
            if not model or not model.get("enabled"):
                raise ValueError("所选模型不存在或已停用")
            if role["kind"] not in model.get("capabilities", []):
                raise ValueError("所选模型不支持此岗位能力")
            role.update(model_id=model["id"], provider=model["provider_name"], model=model["model"])
        else:
            for k in ["provider", "model"]:
                role[k] = text(body.get(k, role[k]), 5000)
            role.pop("model_id", None)
        role["notes"] = text(body.get("notes", role.get("notes", "")), 5000)
        role["seed"] = bool(body.get("seed", role.get("seed", False)))
        if body.get("mode") in ("manual", "api"):
            role["mode"] = body["mode"]
        event(p, f"更新模型岗位：{role['name']}（{'API 自动执行' if role.get('mode') == 'api' else '外部手动执行'}）")
    elif action == "roles_bulk":
        roles_in = body.get("roles")
        if not isinstance(roles_in, list) or len(roles_in) != len(ROLES):
            raise ValueError("批量岗位配置必须完整包含 6 个岗位")
        by_id = {r["id"]: r for r in p["roles"]}
        for idx, base_role in enumerate(ROLES):
            item = roles_in[idx] if isinstance(roles_in[idx], dict) else {}
            role = by_id.get(item.get("id") or base_role["id"])
            if not role:
                raise ValueError("模型岗位不存在")
            mid = text(item.get("model_id", ""), 100) if item.get("model_id") else ""
            if mid:
                model = find_model(mid)
                if not model or not model.get("enabled"):
                    raise ValueError(f"岗位「{role['name']}」所选模型不存在或已停用")
                if role["kind"] not in model.get("capabilities", []):
                    raise ValueError(f"岗位「{role['name']}」所选模型不支持此岗位能力")
                role.update(model_id=model["id"], provider=model["provider_name"], model=model["model"])
            else:
                role["provider"] = text(item.get("provider", role["provider"]), 5000)
                role["model"] = text(item.get("model", role["model"]), 5000)
                role.pop("model_id", None)
            role["notes"] = text(item.get("notes", role.get("notes", "")), 5000)
            role["seed"] = bool(item.get("seed", role.get("seed", False)))
            if item.get("mode") in ("manual", "api"):
                role["mode"] = item["mode"]
        event(p, "批量更新 6 个模型岗位配置")
    elif action == "remove_reference":
        asset_id = text(body.get("asset_id", ""), 100)
        refs = p.get("reference_assets", [])
        target = next((a for a in refs if a["id"] == asset_id), None)
        if not target:
            raise ValueError("参考图不存在")
        p["reference_assets"] = [a for a in refs if a["id"] != asset_id]
        invalidate(p, "brief")
        event(p, f"移除项目参考图：{target.get('name', asset_id)}")
    elif action == "batch":
        role = next((r for r in p["roles"] if r["id"] == body.get("role_id")), None)
        if not role or role["kind"] not in ["image", "video", "audio", "text", "review"]:
            raise ValueError("请选择图片、视频、配音、文本或预检岗位")
        if not role["model"].strip():
            raise ValueError("请先在模型岗位选择或填写模型")
        kind = role["kind"]
        bound_model = None
        provider_snapshot = None
        if role.get("model_id"):
            bound_model = find_model(role["model_id"])
            if not bound_model or not bound_model.get("enabled"):
                raise ValueError("岗位绑定的模型已删除或停用，请重新选择")
            if kind not in bound_model.get("capabilities", []):
                raise ValueError("岗位绑定的模型不支持此任务类型")
            provider_snapshot = dict(model_config(bound_model), protocol=bound_model["protocol"],
                                     access=bound_model["access"], provider_name=bound_model["provider_name"])
            if role.get("mode") == "api" and not model_key_ready(bound_model):
                raise ValueError("模型凭据未就绪，请先配置 API Key 或凭据引用")
        unit_cents = money_cents(body.get("unit_cost", 0), 0, 1000000, "单个任务预估费用")
        reserved = sum(job_cents(j) for j in p["jobs"] if j["status"] != "cancelled")
        batch = uid("batch")
        api_mode = role.get("mode") == "api"
        shots = []
        ids = []
        count = 1
        base = 42
        if kind in ["image", "video", "audio"]:
            ids = body.get("shot_ids", [])
            if not isinstance(ids, list) or not ids or len(ids) != len(set(ids)):
                raise ValueError("请选择不重复的镜头")
            if kind == "audio":
                count = integer(body.get("count", 1), 1, 8, "每镜头候选数")
                if count != 1:
                    raise ValueError("配音任务每次只建立1条")
            else:
                count = integer(body.get("count"), 1, 8, "每镜头候选数")
                base = integer(body.get("seed", 42), 0, 2147483640, "起始种子")
            if len(ids) * count > 100:
                raise ValueError("单批最多100个候选任务")
            planned = len(ids) * count * unit_cents
        elif kind == "text":
            planned = unit_cents
        else:
            ids = body.get("shot_ids", [])
            if not isinstance(ids, list) or not ids or len(ids) != len(set(ids)):
                raise ValueError("请选择不重复的镜头")
            shots = [find_shot(p, sid) for sid in ids]
            for shot in shots:
                if not shot["selected"]:
                    raise ValueError(f"镜头「{shot['title']}」尚未采用素材，无法建立预检任务")
            planned = len(shots) * unit_cents
        if api_mode:
            if body.get("confirm_paid") is not True:
                raise ValueError("API 执行需要先确认预计付费金额")
            limits = load_config().get("limits", {})
            daily_limit = int(limits.get("daily_budget_cents", 0) or 0)
            today = now()[:10]
            spent = daily_budget_summary(today)["used"]
            if daily_limit and spent + planned > daily_limit:
                raise ValueError("超过 config.local.json 的全库跨项目单日预算上限")
        if reserved + planned > budget_cents(p):
            raise ValueError("预计累计成本超过任务书预算，请减少候选或调整预算")
        job_status = "queued" if api_mode else "waiting_external"
        execution = "api" if api_mode else "manual"
        if kind in ["image", "video", "audio"]:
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
                        "model_id": role.get("model_id"), "provider_snapshot": provider_snapshot,
                        "seed": (base+i) if (role["seed"] and kind != "audio") else None, "status": job_status,
                        "estimated_cost": unit_cents / 100, "estimated_cost_cents": unit_cents,
                        "created_at": now(), "asset_id": None,
                        "reference_asset_id": reference, "parameters": parameters,
                        "execution": execution, "request_id": uid("req") if api_mode else None,
                        "cost_status": "estimated", "error": ""})
            event(p, f"建立 API 队列批次，{len(ids)*count} 个任务；费用为提交前预估。" if api_mode
                     else f"建立外部执行批次，{len(ids)*count} 个任务；未调用模型，费用为人工估计。")
        elif kind == "text":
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
                "model_id": role.get("model_id"), "provider_snapshot": provider_snapshot,
                "seed": None, "status": job_status,
                "estimated_cost": unit_cents / 100, "estimated_cost_cents": unit_cents,
                "created_at": now(), "asset_id": None, "reference_asset_id": None,
                "parameters": parameters, "execution": execution,
                "request_id": uid("req") if api_mode else None,
                "cost_status": "estimated", "error": ""})
            event(p, f"建立 API 文本任务：{title}；费用为提交前预估。" if api_mode
                     else f"建立文本任务：{title}；未调用模型，费用为人工估计。")
        else:
            for shot in shots:
                asset = next((a for a in shot["candidates"] if a["id"] == shot["selected"]), None)
                if not asset:
                    raise ValueError(f"镜头「{shot['title']}」的采用素材不存在")
                p["jobs"].append({"id": uid("job"), "batch_id": batch, "shot_id": shot["id"],
                    "shot_title": shot["title"], "kind": "review", "role_id": role["id"],
                    "provider": role["provider"], "model": role["model"],
                    "model_id": role.get("model_id"), "provider_snapshot": provider_snapshot,
                    "prompt": f"对镜头「{shot['title']}」的已采用素材做视觉预检，列出角色一致性、动作、构图和画面缺陷。",
                    "seed": None, "status": job_status,
                    "estimated_cost": unit_cents / 100, "estimated_cost_cents": unit_cents,
                    "created_at": now(), "asset_id": None, "reference_asset_id": asset["id"],
                    "parameters": {"asset_id": asset["id"], "asset_sha256": asset["sha256"],
                                   "asset_file": asset["file"], "asset_mime": asset["mime"],
                                   "keyframe_asset_id": shot_slots(shot).get("keyframe"),
                                   "visual": shot["visual"], "narration": shot["narration"],
                                   "checks": ["角色一致性", "动作与物理合理性", "构图与画面缺陷", "与分镜描述一致"]},
                    "execution": execution, "request_id": uid("req") if api_mode else None,
                    "cost_status": "estimated", "error": ""})
            event(p, f"建立 {'API ' if api_mode else ''}视觉预检任务，{len(shots)} 个镜头；引用已采用素材，不套用生成参数。")
    elif action == "job_status":
        job = next((j for j in p["jobs"] if j["id"] == body["job_id"]), None)
        target_status = body.get("status")
        if not job or target_status not in ["waiting_external", "failed", "cancelled", "queued"]:
            raise ValueError("任务操作不支持")
        if job["asset_id"]:
            raise ValueError("已回填任务不能改状态，请新建补生成批次")
        if job["kind"] in ("text", "review") and job["status"] == "completed" and target_status != "completed":
            raise ValueError("文本/预检任务已完成，需重做请新建任务")
        if target_status == "queued":
            if (job.get("execution") != "api" or job.get("status") != "failed"
                    or job.get("cost_status") != "confirmed" or job.get("actual_cost_cents") != 0):
                raise ValueError("仅支持重试提交前零扣费失败的 API 任务；其余任务请新建批次避免重复扣费")
            limits = load_config().get("limits", {})
            daily_limit = int(limits.get("daily_budget_cents", 0) or 0)
            if daily_limit and job_cents(job) > 0:
                spent = daily_budget_summary(now()[:10])["used"]
                if spent + job_cents(job) > daily_limit:
                    raise ValueError("超过 config.local.json 的全库跨项目单日预算上限")
            job["status"] = "queued"
            job["error"] = ""
            job["cost_status"] = "estimated"
            job["actual_cost_cents"] = None
            job["updated_at"] = now()
            event(p, f"提交前失败任务重新入队：{job['id']}")
        else:
            if (job.get("execution") == "api"
                    and job.get("status") in ("queued", "submitting", "running", "unknown_submit")
                    and target_status != "cancelled"):
                raise ValueError("API 队列任务不能重置为待执行，以免重复扣费；如需重做请新建批次")
            if target_status == "waiting_external" and job["status"] == "cancelled":
                reserved = sum(job_cents(j) for j in p["jobs"] if j["status"] != "cancelled")
                if reserved + job_cents(job) > budget_cents(p):
                    raise ValueError("恢复任务后预计成本超过预算")
            if (target_status == "cancelled" and job.get("execution") == "api"
                    and job.get("status") == "running" and job.get("provider_task_id")):
                try:
                    provider_for_job(job).cancel(job["provider_task_id"])
                except Exception:
                    pass
            job["status"] = target_status
            job["error"] = text(body.get("error", ""), 2000)
            job["updated_at"] = now()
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
        if item.get("provider_snapshot"):
            item["provider_snapshot"].pop("key_ref", None)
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


def redact_model_error(message):
    return redact_secret_text(message)


def same_endpoint_origin(a, b):
    pa, pb = urlparse(str(a or "")), urlparse(str(b or ""))
    return bool(pa.scheme and pa.netloc and pa.scheme == pb.scheme and pa.netloc.lower() == pb.netloc.lower())


def model_mutation(body, existing=None):
    payload = dict(body)
    clone_from = text(payload.pop("clone_key_from", ""), 100) if payload.get("clone_key_from") else ""
    key = payload.pop("key", None)
    if key is not None and key != "":
        key = validate_model_key_format(key)
    else:
        key = None
    model_id = (existing or {}).get("id") or uid("model")
    target_access = payload.get("access", (existing or {}).get("access", "remote"))
    target_protocol = payload.get("protocol", (existing or {}).get("protocol", "openai_compat"))
    if key:
        payload["key_ref"] = keychain_ref(model_id)
    elif target_protocol == "macos_say":
        payload["key_ref"] = ""
    elif not existing and payload.get("key_ref") is None and clone_from:
        source = find_model(clone_from, include_archived=True)
        if not source or source.get("access") != target_access or not same_endpoint_origin(source.get("endpoint"), payload.get("endpoint")):
            raise ValueError("仅允许在同一协议与同一服务主机下复用凭据；修改地址后请重新输入 API Key")
        src_ref = source.get("key_ref", "")
        if src_ref.startswith("env:"):
            payload["key_ref"] = src_ref
        elif src_ref.startswith("keychain:"):
            cloned_secret = secret(src_ref)
            if cloned_secret:
                key = cloned_secret
                payload["key_ref"] = keychain_ref(model_id)
            elif target_access == "remote":
                raise ValueError("源模型的钥匙串凭据不可用，请重新输入 API Key")
    elif existing and payload.get("key_ref") is None:
        if target_access == "local" and existing.get("access") == "remote":
            payload["key_ref"] = ""
        else:
            payload["key_ref"] = existing.get("key_ref", "")
    candidate = validate_model_payload(payload, existing, model_id=model_id, has_new_key=bool(key))
    if key:
        write_model_key(candidate["id"], key)
    return candidate


def archive_model(model_id):
    references = model_references(model_id)
    defaults = load_model_defaults()
    if model_id in defaults.values():
        references.append("默认模型")
    if references:
        raise ValueError("模型仍被引用，请先改绑：" + "；".join(references[:8]))
    models = load_models(True)
    model = find_model(model_id, models)
    if not model:
        raise ValueError("模型不存在")
    model["archived_at"] = now()
    model["enabled"] = False
    save_models(models)
    return model


def restore_model(model_id):
    models = load_models(True)
    model = find_model(model_id, models, include_archived=True)
    if not model:
        raise ValueError("模型不存在")
    model["archived_at"] = None
    model["enabled"] = True
    model["updated_at"] = now()
    save_models(models)
    return model


def model_presets():
    return {
        "cloud": [
            {"id": "deepseek", "name": "DeepSeek", "provider_name": "DeepSeek", "access": "remote",
             "protocol": "openai_compat", "endpoint": "https://api.deepseek.com/v1",
             "model": "deepseek-chat", "capabilities": ["text"], "category": "编剧/分镜",
             "notes": "填写 DeepSeek API Key，支持一键拉取模型。"},
            {"id": "dashscope_compat", "name": "阿里云百炼 / 通义千问", "provider_name": "阿里云百炼", "access": "remote",
             "protocol": "openai_compat", "endpoint": "https://dashscope.aliyuncs.com/compatible-mode/v1",
             "model": "qwen-plus", "capabilities": ["text", "review"], "category": "文本/视觉",
             "notes": "OpenAI 兼容模式，可拉取 qwen-plus、qwen-vl-max 等模型。"},
            {"id": "ark_compat", "name": "火山方舟 / 豆包", "provider_name": "火山方舟", "access": "remote",
             "protocol": "openai_compat", "endpoint": "https://ark.cn-beijing.volces.com/api/v3",
             "model": "", "capabilities": ["text", "image", "review"], "category": "文本/生图/视觉",
             "notes": "填写火山方舟推理接入点 ID（ep-...）或对应模型 ID。"},
            {"id": "siliconflow", "name": "硅基流动 SiliconFlow", "provider_name": "SiliconFlow", "access": "remote",
             "protocol": "openai_compat", "endpoint": "https://api.siliconflow.cn/v1",
             "model": "Qwen/Qwen2.5-7B-Instruct", "capabilities": ["text", "image", "audio", "review"],
             "category": "多能力聚合", "notes": "同一 Key 支持文本、图片、语音及视觉模型，可点击拉取列表。"},
            {"id": "gemini_openai", "name": "Google Gemini（OpenAI 兼容）", "provider_name": "Google Gemini", "access": "remote",
             "protocol": "openai_compat", "endpoint": "https://generativelanguage.googleapis.com/v1beta/openai",
             "model": "gemini-2.5-flash", "capabilities": ["text", "review"], "category": "文本/视觉",
             "notes": "填写 Google AI Studio API Key，走官方 OpenAI 兼容接口，支持文本与多模态视觉预检。"},
            {"id": "zhipu_glm", "name": "智谱 GLM（BigModel）", "provider_name": "智谱 AI", "access": "remote",
             "protocol": "openai_compat", "endpoint": "https://open.bigmodel.cn/api/paas/v4",
             "model": "glm-4-flash", "capabilities": ["text", "image", "review"], "category": "文本/生图/视觉",
             "notes": "填写智谱开放平台 API Key，支持 GLM-4 编剧分镜与 GLM-4V 视觉预检。"},
            {"id": "moonshot_kimi", "name": "月之暗面 Kimi（Moonshot）", "provider_name": "Moonshot AI", "access": "remote",
             "protocol": "openai_compat", "endpoint": "https://api.moonshot.cn/v1",
             "model": "moonshot-v1-8k", "capabilities": ["text"], "category": "编剧/分镜",
             "notes": "填写 Moonshot API Key，可点击拉取全部 Kimi 可用模型。"},
            {"id": "minimax_openai", "name": "MiniMax（海螺开放平台）", "provider_name": "MiniMax", "access": "remote",
             "protocol": "openai_compat", "endpoint": "https://api.minimax.chat/v1",
             "model": "MiniMax-Text-01", "capabilities": ["text", "audio"], "category": "文本/配音",
             "notes": "填写 MiniMax API Key，可按需修改为最新开放模型 ID。"},
            {"id": "openrouter", "name": "OpenRouter 多模型聚合", "provider_name": "OpenRouter", "access": "remote",
             "protocol": "openai_compat", "endpoint": "https://openrouter.ai/api/v1",
             "model": "google/gemini-2.5-flash", "capabilities": ["text", "review"], "category": "聚合网关",
             "notes": "一个 Key 聚合多家主流大模型，支持一键拉取全部可用模型 ID。"},
            {"id": "openai_custom", "name": "OpenAI / 通用聚合站", "provider_name": "OpenAI 兼容站", "access": "remote",
             "protocol": "openai_compat", "endpoint": "https://api.openai.com/v1",
             "model": "gpt-4o-mini", "capabilities": ["text", "image", "audio", "review"],
             "category": "通用", "notes": "填写任意支持 /v1 的 HTTPS 服务地址（含自建中转站）。"},
            {"id": "dashscope_wanx", "name": "阿里云百炼 · 万相异步视频", "provider_name": "阿里云百炼",
             "access": "remote", "protocol": "cloud_media",
             "endpoint": "https://dashscope.aliyuncs.com/api/v1/services/aigc/video-generation/video-synthesis",
             "poll_endpoint": "https://dashscope.aliyuncs.com/api/v1/tasks/{task_id}",
             "health_endpoint": "", "task_id_path": "output.task_id", "status_path": "output.task_status",
             "result_url_path": "output.video_url", "reference_field": "img_url",
             "extra_headers": {"X-DashScope-Async": "enable"},
             "model": "wanx2.1-i2v-turbo", "capabilities": ["video"], "category": "动态镜头",
             "notes": "已预填 X-DashScope-Async 请求头与响应路径；请核对阿里云百炼最新接口字段与已开通模型 ID。"},
            {"id": "dashscope_wanx_img", "name": "阿里云百炼 · 万相异步生图", "provider_name": "阿里云百炼",
             "access": "remote", "protocol": "cloud_media",
             "endpoint": "https://dashscope.aliyuncs.com/api/v1/services/aigc/text2image/image-synthesis",
             "poll_endpoint": "https://dashscope.aliyuncs.com/api/v1/tasks/{task_id}",
             "health_endpoint": "", "task_id_path": "output.task_id", "status_path": "output.task_status",
             "result_url_path": "output.results.0.url", "reference_field": "ref_img",
             "extra_headers": {"X-DashScope-Async": "enable"},
             "model": "wanx2.1-t2i-turbo", "capabilities": ["image"], "category": "关键帧生图",
             "notes": "已预填百炼异步生图路径与请求头；请按账号已开通的万相生图模型 ID 核对。"},
            {"id": "cloud_video_async", "name": "自定义异步图/视频 API（可灵/即梦/Seedance）", "provider_name": "云端异步媒体",
             "access": "remote", "protocol": "cloud_media",
             "endpoint": "",
             "poll_endpoint": "",
             "health_endpoint": "", "task_id_path": "data.task.id", "status_path": "data.status",
             "result_url_path": "data.result.url", "reference_field": "reference_image",
             "extra_headers": {},
             "model": "", "capabilities": ["video"], "category": "动态镜头",
             "notes": "请按厂商文档填写真实 HTTPS 提交地址（如 https://api.xxx.com/v1/videos/generations）和含 {task_id} 的轮询地址（如 https://api.xxx.com/v1/videos/tasks/{task_id}）。"},
        ],
        "local": [
            {"id": "bionic", "name": "Bionic / BionicGPT 本地服务", "provider_name": "Bionic", "access": "local",
             "protocol": "openai_compat", "endpoint": "http://127.0.0.1/v1",
             "model": "", "capabilities": ["text", "review"], "category": "本地模型",
             "notes": "支持 Bionic / BionicGPT 本地 OpenAI 兼容网关（默认 http://127.0.0.1/v1，如使用自定义端口请改为 http://127.0.0.1:<端口>/v1）。若 Bionic 开启了鉴权，直接在下方填 API Key（可选，直存系统钥匙串）后再点「拉取可用模型」。"},
            {"id": "ollama", "name": "Ollama 本机服务", "provider_name": "Ollama", "access": "local",
             "protocol": "openai_compat", "endpoint": "http://127.0.0.1:11434/v1",
             "model": "", "capabilities": ["text", "review"], "category": "本地模型",
             "notes": "免 Key；请先确保本机已运行 ollama serve 并拉取至少一个模型。"},
            {"id": "lm_studio", "name": "LM Studio / LM Studio Bionic", "provider_name": "LM Studio", "access": "local",
             "protocol": "openai_compat", "endpoint": "http://127.0.0.1:1234/v1",
             "model": "", "capabilities": ["text", "review"], "category": "本地模型",
             "notes": "开启 LM Studio Local Server（默认 1234 端口）后可直接拉取已加载模型。"},
            {"id": "open_webui", "name": "Open WebUI / One-API / 本地网关", "provider_name": "本地聚合网关", "access": "local",
             "protocol": "openai_compat", "endpoint": "http://127.0.0.1:3000/v1",
             "model": "", "capabilities": ["text", "image", "audio", "review"], "category": "本地聚合",
             "notes": "支持本机或局域网 One-API / New-API / Open WebUI / LiteLLM（Open WebUI 路径通常为 /api）；可在下方填写本地 API Key。"},
            {"id": "lan_openai", "name": "llama.cpp / vLLM / MLX-LM / 局域网 GPU", "provider_name": "局域网本地服务", "access": "local",
             "protocol": "openai_compat", "endpoint": "http://127.0.0.1:8080/v1",
             "model": "", "capabilities": ["text", "image", "audio", "review"], "category": "本地/局域网",
             "notes": "支持 127.0.0.1、localhost 及局域网私有 IP（如 http://192.168.x.x:8000/v1），可选填本地 API Key。"},
            {"id": "macos_say", "name": "macOS 系统内置配音（零成本）", "provider_name": "macOS 系统语音", "access": "local",
             "protocol": "macos_say", "endpoint": "",
             "model": "Tingting", "capabilities": ["audio"], "category": "本机配音",
             "notes": "免地址免 Key，直接调用系统 say + afconvert 合成中文旁白 WAV，可点扫描音色。"},
            {"id": "local_media", "name": "本地异步媒体 / ComfyUI 网关", "provider_name": "本地媒体服务", "access": "local",
             "protocol": "cloud_media", "endpoint": "http://127.0.0.1:8188/submit",
             "poll_endpoint": "http://127.0.0.1:8188/tasks/{task_id}",
             "health_endpoint": "", "task_id_path": "id", "status_path": "status",
             "result_url_path": "url", "reference_field": "reference_image",
             "extra_headers": {},
             "model": "default", "capabilities": ["image", "video", "audio"], "category": "本地媒体",
             "notes": "本机或局域网私有地址免 Key（也支持可选 API Key）；适合本地 ComfyUI/TTS HTTP 包装网关。"},
        ],
    }


def _discover_hint(message, endpoint, protocol):
    msg = str(message)
    if "11434" in endpoint and ("Connection refused" in msg or "网络不可用" in msg):
        return "本机 Ollama 似乎尚未启动，请在终端执行 ollama serve 或打开 Ollama 客户端后重试。"
    if "1234" in endpoint and ("Connection refused" in msg or "网络不可用" in msg):
        return "请确认 LM Studio 已开启 Local Server（默认 1234 端口）并加载模型。"
    if ("Connection refused" in msg or "网络不可用" in msg) and endpoint.startswith("http://"):
        return "请确认本地模型服务（如 Bionic / Open WebUI / vLLM）已启动，并核对端口号与 /v1 路径。"
    if "HTTP 401" in msg or "HTTP 403" in msg or "凭据未就绪" in msg:
        if endpoint.startswith("http://"):
            return "本地服务返回未授权；如 Bionic / Open WebUI / vLLM 开启了鉴权，请在下方填写 API Key 后重试。"
        return "请检查 API Key 是否正确、未过期，并确认账户已开通对应模型权限。"
    if "HTTP 404" in msg and protocol == "openai_compat":
        return "请核对服务地址末尾是否包含 /v1（如 https://api.deepseek.com/v1 或 http://127.0.0.1/v1）。"
    if "尚未安装任何模型" in msg:
        return "请先执行 ollama pull <模型名>（如 ollama pull qwen2.5:7b）后再连接。"
    return ""


def discover_models(body):
    access = body.get("access", "remote")
    protocol = body.get("protocol", "openai_compat")
    model_capabilities(protocol)
    existing = find_model(text(body.get("model_id", ""), 100), include_archived=True) if body.get("model_id") else None
    clone_from = text(body.get("clone_key_from", ""), 100) if body.get("clone_key_from") else ""
    endpoint = validate_model_endpoint(body.get("endpoint", (existing or {}).get("endpoint", "")), access, protocol)
    cfg = {"endpoint": endpoint, "model": text(body.get("model", ""), 200), "key_ref": ""}
    ephemeral_key = body.get("key")
    if isinstance(ephemeral_key, str) and ephemeral_key.strip():
        cfg["_ephemeral_key"] = validate_model_key_format(ephemeral_key)
    else:
        ref = body.get("key_ref")
        if ref is not None:
            ref = text(ref, 500)
            if ref and (not ref.startswith(("keychain:", "env:")) or not ref.split(":", 1)[1]):
                raise ValueError("凭据引用必须以 keychain: 或 env: 开头")
            cfg["key_ref"] = ref
        elif existing:
            cfg["key_ref"] = existing.get("key_ref", "")
        elif clone_from:
            source = find_model(clone_from, include_archived=True)
            if source and source.get("access") == access and same_endpoint_origin(source.get("endpoint"), endpoint):
                cfg["key_ref"] = source.get("key_ref", "")
    if protocol == "cloud_media":
        poll_raw = text(body.get("poll_endpoint", (existing or {}).get("poll_endpoint", "")), 2000)
        health_raw = text(body.get("health_endpoint", (existing or {}).get("health_endpoint", "")), 2000)
        extra_headers = validate_extra_headers(body.get("extra_headers", (existing or {}).get("extra_headers", {})))
        cfg.update({
            "submit_endpoint": endpoint,
            "poll_endpoint": validate_poll_placeholder(
                validate_model_endpoint(poll_raw, access, protocol, allow_placeholder=True)
            ) if poll_raw else "",
            "health_endpoint": validate_model_endpoint(health_raw, access, protocol) if health_raw else "",
            "extra_headers": extra_headers,
        })
    provider = build_provider(protocol, cfg)
    started = time.monotonic()
    try:
        if protocol == "openai_compat":
            models = provider.list_models()
            latency = round((time.monotonic() - started) * 1000)
            if not models:
                hint = "请先执行 ollama pull <模型名>。" if "11434" in endpoint else "接口未返回模型清单，可手动填写模型 ID。"
                return {"ok": True, "models": [], "latency_ms": latency, "message": "服务可达，但列表为空", "hint": hint}
            return {"ok": True, "models": models, "latency_ms": latency,
                    "message": f"已发现 {len(models)} 个可用模型", "hint": ""}
        if protocol == "macos_say":
            voices = provider.list_models()
            latency = round((time.monotonic() - started) * 1000)
            return {"ok": True, "models": voices, "latency_ms": latency,
                    "message": f"已扫描 {len(voices)} 个本机音色", "hint": ""}
        res = provider.test_connection()
        latency = round((time.monotonic() - started) * 1000)
        return {"ok": bool(res.get("ok")), "models": [], "latency_ms": latency,
                "message": res.get("message") or "端点可达", "hint": ""}
    except Exception as error:
        cleaned = redact_model_error(str(error))
        raise ValueError(cleaned + ((" · " + _discover_hint(cleaned, endpoint, protocol)) if _discover_hint(cleaned, endpoint, protocol) else "")) from error


def system_runtime():
    limits = dict(load_config().get("limits") or {})
    import render as render_module
    ffmpeg = render_module.find_binary("ffmpeg", limits)
    ffprobe = render_module.find_binary("ffprobe", limits)
    ollama_bin = shutil.which("ollama")
    ollama_models = []
    ollama_running = False
    try:
        req = urllib.request.Request("http://127.0.0.1:11434/api/tags")
        with urllib.request.urlopen(req, timeout=0.6) as resp:
            if resp.status == 200:
                ollama_running = True
                data = json.loads(resp.read() or b"{}")
                ollama_models = [str(m.get("name")) for m in data.get("models", []) if m.get("name")]
    except Exception:
        pass
    say_voices = []
    if build_provider is not None:
        try:
            say_voices = build_provider("macos_say", {}).list_models()
        except Exception:
            say_voices = []
    return {
        "ollama": {"installed": bool(ollama_bin), "running": ollama_running,
                   "endpoint": "http://127.0.0.1:11434/v1", "models": ollama_models[:30]},
        "macos_say": {"ready": bool(shutil.which("say") and shutil.which("afconvert")),
                      "voices": say_voices[:30]},
        "ffmpeg": {"ready": bool(ffmpeg and ffprobe), "ffmpeg_path": ffmpeg or limits.get("ffmpeg_path", ""),
                   "ffprobe_path": ffprobe or limits.get("ffprobe_path", "")},
        "limits": {
            "daily_budget_cents": int(limits.get("daily_budget_cents", 0) or 0),
            "ffmpeg_path": str(limits.get("ffmpeg_path") or ""),
            "ffprobe_path": str(limits.get("ffprobe_path") or ""),
            "burn_subtitles": bool(limits.get("burn_subtitles", True)),
        },
    }


def save_limits(body):
    daily_cents = integer(body.get("daily_budget_cents", 0), 0, 100000000, "单日预算上限（分）")
    ffmpeg_path = text(body.get("ffmpeg_path", ""), 1000)
    ffprobe_path = text(body.get("ffprobe_path", ""), 1000)
    burn_subtitles = bool(body.get("burn_subtitles", True))
    with LOCK:
        cfg = load_config()
        if not isinstance(cfg, dict):
            cfg = {}
        cfg["limits"] = {
            "daily_budget_cents": daily_cents,
            "ffmpeg_path": ffmpeg_path,
            "ffprobe_path": ffprobe_path,
            "burn_subtitles": burn_subtitles,
        }
        temp = CONFIG_PATH.parent / (".config-" + uuid.uuid4().hex + ".part")
        try:
            with temp.open("w", encoding="utf-8") as handle:
                json.dump(cfg, handle, ensure_ascii=False, indent=2)
                handle.write("\n")
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(temp, CONFIG_PATH)
        finally:
            temp.unlink(missing_ok=True)
    return system_runtime()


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
            if path == "/api/models":
                archived = parse_qs(urlparse(self.path).query).get("archived") == ["1"]
                return self.send(200, {"models": [public_model(m) for m in load_models(archived)],
                                       "defaults": load_model_defaults(),
                                       "protocols": [
                                           {"id": "openai_compat", "name": "OpenAI 兼容 HTTP API",
                                            "capabilities": model_capabilities("openai_compat")},
                                           {"id": "cloud_media", "name": "异步云端 / 本地媒体 API（含视频）",
                                            "capabilities": model_capabilities("cloud_media")},
                                           {"id": "macos_say", "name": "macOS 系统语音（免费配音）",
                                            "capabilities": model_capabilities("macos_say")},
                                       ]})
            if path == "/api/models/presets":
                return self.send(200, model_presets())
            if path == "/api/system/runtime":
                return self.send(200, system_runtime())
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
                                z.writestr("project.json", json.dumps({"format": "frameflow-project-v2", "project": present(p), "timeline": timeline(p)}, ensure_ascii=False, indent=2))
                                z.writestr("tasks.json", json.dumps(task_package(p), ensure_ascii=False, indent=2))
                                z.writestr("subtitles-draft.srt", srt(p))
                                z.writestr("subtitles.srt", srt(p))
                                z.writestr("READ-ME.txt", "FrameFlow 项目交接包\nproject.json 包含全部制作数据、多轨采用关系、任务参数和时间线（已脱敏，不含任何密钥或 key_ref）。\ntasks.json 为 frameflow-task-package-v2。\nmedia/ 保存原始候选及当前成片。\nadopted/ 按镜头序号提供画面、配音与背景音乐，可直接拖入剪辑器。\nsubtitles.srt 依据当前镜头时长生成，配音校时后应重新导出。\n工作台支持外部手动回填、API 自动队列、故事板连播及本机 FFmpeg 一键合成成片；也可在外部剪辑器精剪后回导审核。\n导出状态：" + ("人工审核已通过" if p["approvals"].get("review") else "草稿，尚未通过完整人工审核") + "\n")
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
            if path == "/api/models/discover":
                try:
                    return self.send(200, discover_models(body))
                except ValueError as error:
                    return self.send(400, {"ok": False, "error": str(error)})
            if path == "/api/models/test":
                model_id = text(body.get("id", ""), 100)
                model = find_model(model_id)
                if not model or not model.get("enabled"):
                    raise ValueError("模型不存在或已停用")
                try:
                    result = test_model(model)
                except Exception as error:
                    with LOCK:
                        models = load_models(True)
                        target = find_model(model_id, models)
                        if target:
                            target.update(connection_status="failed", last_tested_at=now(),
                                          last_error=redact_model_error(str(error)))
                            save_models(models)
                    return self.send(400, {"ok": False, "error": redact_model_error(str(error))[:300]})
                with LOCK:
                    models = load_models(True)
                    target = find_model(model_id, models)
                    if target:
                        target.update(connection_status="connected", last_tested_at=now(), last_error="")
                        save_models(models)
                return self.send(200, result)
            model_match = re.fullmatch(r"/api/models/(create|update|archive|restore)", path)
            if model_match:
                action = model_match[1]
                if action == "archive":
                    model_id = text(body.get("id", ""), 100)
                    references = model_references(model_id)
                    if model_id in load_model_defaults().values():
                        references.append("默认模型")
                    if references:
                        return self.send(409, {"error": "模型仍被引用，请先改绑：" + "；".join(references[:8])})
                    with LOCK:
                        return self.send(200, {"model": public_model(archive_model(model_id))})
                if action == "restore":
                    model_id = text(body.get("id", ""), 100)
                    with LOCK:
                        return self.send(200, {"model": public_model(restore_model(model_id))})
                existing = find_model(text(body.get("id", ""), 100)) if action == "update" else None
                if action == "update" and not existing:
                    raise ValueError("模型不存在")
                candidate = model_mutation(body, existing)
                with LOCK:
                    models = load_models(True)
                    current = find_model(candidate["id"], models)
                    if action == "update" and not current:
                        raise ValueError("模型已被删除")
                    if current:
                        index = models.index(current)
                        models[index] = candidate
                    else:
                        models.append(candidate)
                    save_models(models)
                    return self.send(201 if action == "create" else 200, {"model": public_model(candidate)})
            if path == "/api/models/defaults":
                defaults = body.get("defaults")
                if not isinstance(defaults, dict):
                    raise ValueError("默认模型格式不正确")
                cleaned = {}
                for role in ROLES:
                    model_id = defaults.get(role["id"])
                    if not model_id:
                        continue
                    model = find_model(model_id)
                    if not model or not model.get("enabled") or role["kind"] not in model["capabilities"]:
                        raise ValueError("默认模型不存在、已停用或能力不匹配")
                    cleaned[role["id"]] = model_id
                with LOCK:
                    write_setting("model_defaults", json.dumps(cleaned, ensure_ascii=False))
                    with connect() as db:
                        row = db.execute("SELECT value FROM settings WHERE key='default_roles'").fetchone()
                    if row:
                        try:
                            saved_roles = json.loads(row[0])
                        except (ValueError, TypeError):
                            saved_roles = None
                        if isinstance(saved_roles, list) and len(saved_roles) == len(ROLES):
                            for role in saved_roles:
                                rid = role.get("id")
                                mid = cleaned.get(rid)
                                if mid:
                                    bound = find_model(mid)
                                    if bound:
                                        role.update(model_id=mid, provider=bound["provider_name"], model=bound["model"])
                                elif role.get("model_id"):
                                    role.pop("model_id", None)
                                    role.update(provider="待选择", model="", mode="manual")
                            write_setting("default_roles", json.dumps(saved_roles, ensure_ascii=False))
                return self.send(200, {"defaults": cleaned})
            if path == "/api/model-keys":
                model = find_model(text(body.get("id", ""), 100))
                if not model:
                    raise ValueError("模型不存在")
                key_action = body.get("action", "set")
                if key_action == "delete":
                    delete_model_key(model["id"])
                    with LOCK:
                        models = load_models(True)
                        target = find_model(model["id"], models)
                        if not target:
                            raise ValueError("模型已被删除")
                        target["key_ref"] = ""
                        target["connection_status"] = "untested"
                        target["last_tested_at"] = None
                        target["last_error"] = ""
                        target["updated_at"] = now()
                        save_models(models)
                        return self.send(200, {"model": public_model(target)})
                key = validate_model_key_format(body.get("key", ""))
                write_model_key(model["id"], key)
                with LOCK:
                    models = load_models(True)
                    target = find_model(model["id"], models)
                    if not target:
                        raise ValueError("模型已被删除")
                    target["key_ref"] = keychain_ref(model["id"])
                    target["connection_status"] = "untested"
                    target["last_tested_at"] = None
                    target["last_error"] = ""
                    target["updated_at"] = now()
                    save_models(models)
                    return self.send(200, {"model": public_model(target)})
            if path == "/api/settings/limits":
                return self.send(200, save_limits(body))
            with LOCK:
                if path == "/api/providers/test":
                    try:
                        result = provider_for(body.get("name", "")).test_connection()
                        return self.send(200, {"ok": bool(result.get("ok")), "message": result.get("message") or ("连接成功" if result.get("ok") else "连接失败")})
                    except Exception as error:
                        return self.send(400, {"ok": False, "error": redact_model_error(str(error))[:300]})
                if path == "/api/settings":
                    roles = body.get("default_roles")
                    if not isinstance(roles, list) or len(roles) != len(ROLES):
                        raise ValueError("默认岗位必须完整包含 6 个岗位")
                    normalized_roles = []
                    for idx, base_role in enumerate(ROLES):
                        item = roles[idx] if isinstance(roles[idx], dict) else {}
                        entry = copy.deepcopy(base_role)
                        entry["notes"] = text(item.get("notes", entry["notes"]), 5000)
                        entry["seed"] = bool(item.get("seed", entry["seed"]))
                        entry["mode"] = item["mode"] if item.get("mode") in ("manual", "api") else "manual"
                        mid = text(item.get("model_id", ""), 100) if item.get("model_id") else ""
                        if mid:
                            bound = find_model(mid)
                            if not bound or not bound.get("enabled") or entry["kind"] not in bound.get("capabilities", []):
                                raise ValueError(f"岗位「{entry['name']}」绑定的模型不存在、已停用或能力不匹配")
                            entry.update(model_id=bound["id"], provider=bound["provider_name"], model=bound["model"])
                        else:
                            entry["provider"] = text(item.get("provider", entry["provider"]), 5000)
                            entry["model"] = text(item.get("model", entry["model"]), 5000)
                            entry.pop("model_id", None)
                        normalized_roles.append(entry)
                    write_setting("default_roles", json.dumps(normalized_roles, ensure_ascii=False))
                    synced_defaults = {r["id"]: r["model_id"] for r in normalized_roles if r.get("model_id")}
                    write_setting("model_defaults", json.dumps(synced_defaults, ensure_ascii=False))
                    return self.send(200, {"default_roles": normalized_roles, "defaults": synced_defaults})
                if path == "/api/projects":
                    p = new_project(text(body.get("name", "新视频项目"), 100) or "新视频项目")
                    copied_files = []
                    try:
                        if body.get("copy_from"):
                            source = load_project(body["copy_from"])
                            p["roles"] = copy.deepcopy(source.get("roles", p["roles"]))
                            p["brief"]["style"] = source.get("brief", {}).get("style", "")
                            p["brief"]["style_anchor"] = source.get("brief", {}).get("style_anchor", "")
                            cloned_refs = []
                            for ref in source.get("reference_assets", []):
                                src_file = DATA / "media" / ref["file"]
                                if not src_file.is_file():
                                    continue
                                new_aid = uid("asset")
                                ext = Path(ref["file"]).suffix.lower() or ".png"
                                dst_name = new_aid + ext
                                dst_file = DATA / "media" / dst_name
                                temp_file = DATA / "media" / (".clone-" + uuid.uuid4().hex + ".part")
                                try:
                                    shutil.copyfile(src_file, temp_file)
                                    os.replace(temp_file, dst_file)
                                finally:
                                    temp_file.unlink(missing_ok=True)
                                copied_files.append(dst_file)
                                item = copy.deepcopy(ref)
                                item.update(id=new_aid, file=dst_name, created_at=now(), slot="reference")
                                cloned_refs.append(item)
                            p["reference_assets"] = cloned_refs
                        event(p, "创建本地项目")
                        save_project(p, bump_rev=False)
                    except Exception:
                        for orphan in copied_files:
                            orphan.unlink(missing_ok=True)
                        raise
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
    parser.add_argument("--set-key", metavar="PROVIDER_OR_MODEL", help="隐藏输入并把凭据写入 macOS 钥匙串")
    args = parser.parse_args()
    if args.set_key:
        target = args.set_key
        account, service = ("frameflow", target)
        if target.startswith("model:"):
            account, service = target[6:], "frameflow"
        elif target.startswith("model_"):
            account, service = target, "frameflow"
        secret_value = getpass.getpass(f"输入 {target} API Key（不会回显）：")
        if not secret_value.strip():
            print("未输入内容，未写入钥匙串。")
            raise SystemExit(1)
        result = subprocess.run(
            ["/usr/bin/security", "add-generic-password", "-a", account,
             "-s", service, "-U", "-w", secret_value],
            capture_output=True, text=True)
        if result.returncode != 0:
            print("写入钥匙串失败，请检查系统钥匙串权限。")
            raise SystemExit(1)
        print(f"已把 {target} 凭据写入系统钥匙串；远程模型可在页面填写 key_ref，或重新输入 Key。")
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
                WORKER = Worker(load_queue_jobs, update_queue_job, provider_for_job,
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
