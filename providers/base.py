"""Provider contract and shared standard-library helpers."""
import base64
import ipaddress
import json
import mimetypes
import os
from pathlib import Path
import re
import subprocess
import urllib.error
import urllib.request


class ProviderError(RuntimeError):
    pass


class PreSubmitError(ProviderError):
    """Validation or credential failure before any remote API request is sent."""
    pass


def redact_secret_text(message):
    message = re.sub(r"(?i)(bearer\s+)[^\s\"']+", r"\1[已隐藏]", str(message))
    message = re.sub(r"(?i)(api[_-]?key[\"']?\s*[:=]\s*)[^\s,}\"']+", r"\1[已隐藏]", message)
    message = re.sub(r"\b(?:sk-|AIza|gsk_|bionic_|github_pat_)[A-Za-z0-9_\-]{6,}\b", "[已隐藏]", message)
    return re.sub(r"(https?://)[^/\s:@]+:[^/\s@]+@", r"\1[已隐藏]@", message)[:500]


def is_local_or_lan_host(host):
    if not host:
        return False
    clean = str(host).strip().strip("[]").lower()
    if clean in ("localhost", "127.0.0.1", "::1") or clean.endswith(".local"):
        return True
    try:
        ip = ipaddress.ip_address(clean)
    except ValueError:
        return False
    return (ip.is_loopback or ip.is_private or ip.is_link_local) and not ip.is_unspecified and not ip.is_multicast


def detect_media_format(content, content_type="", default_ext=".bin", default_mime="application/octet-stream"):
    raw = content or b""
    if raw.startswith(b"\x89PNG\r\n\x1a\n"):
        return ".png", "image/png"
    if raw.startswith(b"\xff\xd8\xff"):
        return ".jpg", "image/jpeg"
    if len(raw) >= 12 and raw[:4] == b"RIFF" and raw[8:12] == b"WEBP":
        return ".webp", "image/webp"
    if len(raw) >= 12 and raw[:4] == b"RIFF" and raw[8:12] == b"WAVE":
        return ".wav", "audio/wav"
    if raw.startswith(b"ID3") or (len(raw) > 1 and raw[0] == 255 and (raw[1] & 224) == 224):
        return ".mp3", "audio/mpeg"
    if len(raw) >= 12 and raw[4:8] in (b"ftyp", b"moov", b"wide", b"mdat", b"free"):
        if raw[4:8] == b"ftyp" and raw[8:12].startswith((b"M4A ", b"M4B ")):
            return ".m4a", "audio/mp4"
        if raw[4:8] == b"ftyp" and raw[8:12] == b"qt  ":
            return ".mov", "video/quicktime"
        return ".mp4", "video/mp4"
    ct = (content_type or "").split(";")[0].strip().lower()
    by_ct = {
        "image/png": (".png", "image/png"),
        "image/jpeg": (".jpg", "image/jpeg"),
        "image/jpg": (".jpg", "image/jpeg"),
        "image/webp": (".webp", "image/webp"),
        "audio/mpeg": (".mp3", "audio/mpeg"),
        "audio/mp3": (".mp3", "audio/mpeg"),
        "audio/wav": (".wav", "audio/wav"),
        "audio/x-wav": (".wav", "audio/wav"),
        "audio/wave": (".wav", "audio/wav"),
        "audio/mp4": (".m4a", "audio/mp4"),
        "audio/x-m4a": (".m4a", "audio/mp4"),
        "video/mp4": (".mp4", "video/mp4"),
        "video/quicktime": (".mov", "video/quicktime"),
    }
    return by_ct.get(ct, (default_ext, default_mime))


def secret(ref):
    """Resolve env:VAR / keychain:service/account references without logging values."""
    if not ref:
        return ""
    if ref.startswith("env:"):
        return os.environ.get(ref[4:], "")
    if ref.startswith("keychain:"):
        target = ref[9:]
        account, _, service = target.partition("/")
        service = service or "frameflow"
        result = subprocess.run(
            ["/usr/bin/security", "find-generic-password", "-a", account, "-s", service, "-w"],
            capture_output=True, text=True, check=False)
        return result.stdout.strip() if result.returncode == 0 else ""
    return ""


def resolve_key(config):
    """Resolve in-memory ephemeral key for pre-save testing or persisted key_ref."""
    cfg = config or {}
    ephemeral = cfg.get("_ephemeral_key")
    if isinstance(ephemeral, str) and ephemeral.strip():
        return ephemeral.strip()
    return secret(cfg.get("key_ref"))


def http_json(url, payload=None, headers=None, timeout=60, method=None):
    body = None
    request_headers = {"Content-Type": "application/json"}
    request_headers.update(headers or {})
    if payload is not None:
        body = json.dumps(payload).encode()
    request = urllib.request.Request(url, data=body, headers=request_headers, method=method)
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            raw = response.read()
            return response.status, json.loads(raw) if raw else {}
    except urllib.error.HTTPError as error:
        detail = redact_secret_text(error.read().decode("utf-8", "replace")[:500])
        raise ProviderError(f"HTTP {error.code}: {detail}") from error
    except (urllib.error.URLError, TimeoutError, OSError) as error:
        raise ProviderError("网络不可用：" + redact_secret_text(str(error))) from error
    except json.JSONDecodeError as error:
        raise ProviderError("供应商返回的不是 JSON") from error


class Provider:
    name = "base"

    def __init__(self, config):
        self.config = config or {}
        self.data_dir = None

    def _asset_path_and_mime(self, asset_id):
        if not self.data_dir or not re.fullmatch(r"asset_[a-f0-9]{12}", str(asset_id or "")):
            return None, ""
        matches = sorted((Path(self.data_dir) / "media").glob(asset_id + ".*"))
        if not matches:
            return None, ""
        path = matches[0]
        ext_map = {
            ".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".webp": "image/webp",
            ".mp4": "video/mp4", ".mov": "video/quicktime", ".mp3": "audio/mpeg",
            ".wav": "audio/wav", ".m4a": "audio/mp4",
        }
        mime = ext_map.get(path.suffix.lower()) or mimetypes.guess_type(path.name)[0] or "application/octet-stream"
        return path, mime

    def reference_data_uri(self, job, images_only=False):
        """Return an adopted/reference asset as a data URI without leaking paths."""
        asset_id = (job or {}).get("reference_asset_id") or ""
        path, mime = self._asset_path_and_mime(asset_id)
        if images_only:
            if path and not mime.startswith("image/"):
                fallback_id = ((job or {}).get("parameters") or {}).get("keyframe_asset_id") or ""
                fb_path, fb_mime = self._asset_path_and_mime(fallback_id)
                if fb_path and fb_mime.startswith("image/"):
                    path, mime = fb_path, fb_mime
                else:
                    raise PreSubmitError("当前镜头采用的是视频且未采用关键帧图片，视觉预检仅支持图片输入；请先采用关键帧或人工审看")
            if path and path.stat().st_size > 20 * 1024 * 1024:
                raise PreSubmitError("视觉预检参考图超过 20MB 上限，请先压缩")
        if not path:
            return ""
        return f"data:{mime};base64," + base64.b64encode(path.read_bytes()).decode("ascii")

    def generation_prompt(self, job):
        parts = [str(job.get("prompt") or "").strip()]
        params = job.get("parameters") or {}
        if params.get("style"):
            parts.append("视觉风格：" + str(params["style"]).strip())
        if params.get("style_anchor"):
            parts.append("固定视觉锚点：" + str(params["style_anchor"]).strip())
        return "；".join(part for part in parts if part)

    def capabilities(self):
        return {"text": False, "image": False, "video": False, "audio": False, "review": False}

    def list_models(self):
        return []

    def test_connection(self):
        raise NotImplementedError

    def submit(self, job, request_id):
        raise NotImplementedError

    def poll(self, task_id, job=None):
        return {"status": "failed", "error": "供应商不支持轮询"}

    def cancel(self, task_id):
        return {"status": "cancelled"}

    def download(self, task):
        raise ProviderError("该供应商不支持下载")
