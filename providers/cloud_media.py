"""Configurable cloud/LAN image/TTS/video adapter."""
import base64
import json
import socket
import urllib.error
import urllib.parse
import urllib.request
from .base import (
    PreSubmitError,
    Provider,
    ProviderError,
    detect_media_format,
    http_json,
    is_local_or_lan_host,
    redact_secret_text,
    resolve_key,
)


def get_path(data, path, default=None):
    """Read dot/nested paths such as data.task.id or items.0.url."""
    value = data
    for part in str(path).split("."):
        if isinstance(value, dict):
            value = value.get(part)
        elif isinstance(value, list) and part.isdigit() and int(part) < len(value):
            value = value[int(part)]
        else:
            return default
    return value


class CloudMediaProvider(Provider):
    name = "cloud_media"

    def capabilities(self):
        return {"text": False, "image": True, "video": True, "audio": True, "review": False}

    def _submit_endpoint(self, kind):
        key = {"image": "image_endpoint", "audio": "tts_endpoint", "video": "video_endpoint"}.get(kind, "")
        return str(
            (key and self.config.get(key))
            or self.config.get("submit_endpoint")
            or self.config.get("endpoint")
            or ""
        ).strip()

    def _any_endpoint(self):
        for key in ("health_endpoint", "video_endpoint", "image_endpoint", "tts_endpoint", "submit_endpoint", "endpoint"):
            val = str(self.config.get(key) or "").strip()
            if val:
                return val
        return ""

    def _local(self):
        url = self._any_endpoint()
        host = urllib.parse.urlparse(url).hostname or ""
        return is_local_or_lan_host(host)

    def _headers(self):
        headers = {}
        extra = self.config.get("extra_headers")
        if isinstance(extra, dict):
            for k, v in extra.items():
                if isinstance(k, str) and isinstance(v, str) and k.strip():
                    headers[k.strip()] = v.strip()
        key = resolve_key(self.config)
        if not key:
            if self._local():
                return headers
            raise PreSubmitError("凭据未就绪：请在模型库配置 API Key 或凭据引用")
        headers["Authorization"] = "Bearer " + key
        return headers

    def _cost_meta(self):
        if self._local():
            return {"cost_status": "confirmed", "actual_cost_cents": 0}
        return {"cost_status": "unknown"}

    def test_connection(self):
        headers = self._headers()
        url = str(self.config.get("health_endpoint") or "").strip()
        if url:
            status, _ = http_json(url, headers=headers, timeout=15)
            return {"ok": status < 400, "message": "健康检查通过"}
        target = self._any_endpoint()
        if not target:
            raise PreSubmitError("未配置服务提交地址")
        parsed = urllib.parse.urlparse(target)
        if not parsed.hostname:
            raise PreSubmitError("服务地址格式不正确")
        port = parsed.port or (443 if parsed.scheme == "https" else 80)
        try:
            with socket.create_connection((parsed.hostname, port), timeout=8):
                pass
        except OSError as error:
            raise ProviderError("服务地址不可达：" + redact_secret_text(str(error))) from error
        return {"ok": True, "message": "凭据与端点可达（异步媒体接口无独立健康端点，首次提交时校验）"}

    def _model_name(self, job, legacy_key):
        return (job or {}).get("model") or self.config.get("model") or self.config.get(legacy_key)

    def _download(self, url, default_ext, default_mime, timeout=60):
        try:
            with urllib.request.urlopen(url, timeout=timeout) as response:
                raw = response.read()
                ext, mime = detect_media_format(raw, response.headers.get("Content-Type", ""), default_ext, default_mime)
                return raw, ext, mime
        except (urllib.error.HTTPError, urllib.error.URLError, TimeoutError, OSError) as error:
            raise ProviderError("下载生成结果失败：" + redact_secret_text(str(error))) from error

    def submit(self, job, request_id):
        kind = job.get("kind")
        headers = self._headers()
        cost = self._cost_meta()
        base_params = dict(self.config.get("request_params") or {})
        if kind == "image":
            endpoint = self._submit_endpoint("image")
            if not endpoint:
                raise PreSubmitError("未配置图像提交地址（endpoint/image_endpoint）")
            payload = dict(base_params)
            payload.update({"model": self._model_name(job, "image_model"),
                            "prompt": self.generation_prompt(job), "n": 1})
            if job.get("seed") is not None:
                payload["seed"] = job["seed"]
            ratio = (job.get("parameters") or {}).get("ratio")
            if ratio and "aspect_ratio" not in payload and "ratio" not in payload:
                payload["ratio"] = ratio
            _, data = http_json(endpoint, payload, headers)
            item = (data.get("data") or [{}])[0] if isinstance(data.get("data"), list) else {}
            if item.get("b64_json"):
                raw = base64.b64decode(item["b64_json"])
                ext, mime = detect_media_format(raw, "", ".png", "image/png")
                return {"status": "completed", "content": raw, "ext": ext, "mime": mime, **cost}
            direct_url = item.get("url") or get_path(data, self.config.get("result_url_path", "url"))
            if direct_url and isinstance(direct_url, str) and direct_url.startswith(("http://", "https://")):
                raw, ext, mime = self._download(direct_url, ".png", "image/png", timeout=60)
                return {"status": "completed", "content": raw, "ext": ext, "mime": mime, **cost}
            if str(self.config.get("poll_endpoint") or "").strip():
                task_id = get_path(data, self.config.get("task_id_path", "id"))
                if task_id:
                    return {"status": "running", "task_id": str(task_id)}
            raise ProviderError("图像响应缺少可用结果或异步任务 ID")
        if kind == "audio":
            endpoint = self._submit_endpoint("audio")
            if not endpoint:
                raise PreSubmitError("未配置配音提交地址（endpoint/tts_endpoint）")
            payload = dict(base_params)
            payload.update({"model": self._model_name(job, "tts_model"),
                            "input": job.get("prompt", ""),
                            "voice": payload.get("voice") or self.config.get("voice", "alloy")})
            request = urllib.request.Request(endpoint, data=json.dumps(payload).encode(),
                                             headers={**headers, "Content-Type": "application/json"})
            try:
                with urllib.request.urlopen(request, timeout=120) as response:
                    raw = response.read()
                    ext, mime = detect_media_format(raw, response.headers.get("Content-Type", ""), ".mp3", "audio/mpeg")
                    return {"status": "completed", "content": raw, "ext": ext, "mime": mime, **cost}
            except urllib.error.HTTPError as error:
                raise ProviderError("语音接口 HTTP " + str(error.code)) from error
            except (urllib.error.URLError, TimeoutError, OSError) as error:
                raise ProviderError("语音服务连接失败：" + redact_secret_text(str(error))) from error
        if kind == "video":
            endpoint = self._submit_endpoint("video")
            if not endpoint:
                raise PreSubmitError("未配置视频提交地址（endpoint/video_endpoint）")
            poll_tpl = str(self.config.get("poll_endpoint") or "").strip()
            if not poll_tpl:
                raise PreSubmitError("异步视频模型未配置轮询地址（poll_endpoint）")
            payload = dict(base_params)
            payload.update({"model": self._model_name(job, "video_model"),
                            "prompt": self.generation_prompt(job)})
            for key in ("ratio", "duration"):
                if (job.get("parameters") or {}).get(key):
                    payload[key] = job["parameters"][key]
            if job.get("seed") is not None:
                payload["seed"] = job["seed"]
            reference = self.reference_data_uri(job)
            if reference:
                payload[self.config.get("reference_field", "reference_image")] = reference
            _, data = http_json(endpoint, payload, headers)
            task_id = get_path(data, self.config.get("task_id_path", "id"))
            if not task_id:
                raise ProviderError("视频响应缺少任务 ID")
            return {"status": "running", "task_id": str(task_id)}
        raise PreSubmitError("该媒体适配器不支持此任务类型")

    def poll(self, task_id, job=None):
        poll_tpl = str(self.config.get("poll_endpoint") or "").strip()
        if not poll_tpl:
            return {"status": "failed", "error": "缺少轮询地址 poll_endpoint"}
        safe_id = urllib.parse.quote(str(task_id), safe="")
        try:
            poll_url = poll_tpl.format(task_id=safe_id)
        except (KeyError, ValueError, IndexError):
            return {"status": "failed", "error": "轮询地址模板格式不正确，应包含 {task_id}"}
        _, data = http_json(poll_url, headers=self._headers(), timeout=30)
        state = str(get_path(data, self.config.get("status_path", "status"), "")).lower()
        if state in ("succeeded", "success", "completed", "done"):
            url = get_path(data, self.config.get("result_url_path", "url"))
            if not url:
                return {"status": "failed", "error": "完成响应缺少结果 URL"}
            kind = (job or {}).get("kind", "video")
            default_ext, default_mime = {
                "image": (".png", "image/png"),
                "audio": (".mp3", "audio/mpeg"),
            }.get(kind, (".mp4", "video/mp4"))
            raw, ext, mime = self._download(url, default_ext, default_mime, timeout=120)
            return {"status": "completed", "content": raw, "ext": ext, "mime": mime, **self._cost_meta()}
        if state in ("failed", "error", "cancelled"):
            err_msg = None
            for err_path in (self.config.get("error_path") or "message", "message", "error.message", "output.message", "data.message"):
                val = get_path(data, err_path)
                if val:
                    err_msg = val
                    break
            return {"status": "failed" if state != "cancelled" else "cancelled",
                    "error": redact_secret_text(err_msg or state)}
        return {"status": "running"}
