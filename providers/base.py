"""Provider contract and shared standard-library helpers."""
import base64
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
        detail = error.read().decode("utf-8", "replace")[:500]
        raise ProviderError(f"HTTP {error.code}: {detail}") from error
    except (urllib.error.URLError, TimeoutError, OSError) as error:
        raise ProviderError(f"网络不可用：{error}") from error
    except json.JSONDecodeError as error:
        raise ProviderError("供应商返回的不是 JSON") from error


class Provider:
    name = "base"

    def __init__(self, config):
        self.config = config or {}
        self.data_dir = None

    def reference_data_uri(self, job):
        """Return an adopted/reference asset as a data URI without leaking paths."""
        asset_id = (job or {}).get("reference_asset_id") or ""
        if not self.data_dir or not re.fullmatch(r"asset_[a-f0-9]{12}", asset_id):
            return ""
        matches = sorted((Path(self.data_dir) / "media").glob(asset_id + ".*"))
        if not matches:
            return ""
        path = matches[0]
        mime = mimetypes.guess_type(path.name)[0] or "application/octet-stream"
        if path.suffix.lower() == ".m4a":
            mime = "audio/mp4"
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
