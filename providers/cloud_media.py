"""Configurable cloud image/TTS/video adapter. Async mapping lives in config.local.json."""
import base64
import json
import urllib.request
from .base import Provider, ProviderError, http_json, secret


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

    def _headers(self):
        key = secret(self.config.get("key_ref"))
        if not key:
            raise ProviderError("凭据未就绪：请用 server.py --set-key 配置")
        return {"Authorization": "Bearer " + key}

    def test_connection(self):
        url = self.config.get("health_endpoint")
        if not url:
            raise ProviderError("未配置 health_endpoint")
        status, _ = http_json(url, headers=self._headers(), timeout=15)
        return {"ok": status < 400}

    def submit(self, job, request_id):
        kind = job.get("kind")
        headers = self._headers()
        if kind == "image":
            payload = {"model": self.config.get("image_model"),
                       "prompt": self.generation_prompt(job), "n": 1}
            _, data = http_json(self.config["image_endpoint"], payload, headers)
            item = (data.get("data") or [{}])[0]
            if item.get("b64_json"):
                return {"status": "completed", "content": base64.b64decode(item["b64_json"]),
                        "ext": ".png", "mime": "image/png"}
            if item.get("url"):
                with urllib.request.urlopen(item["url"], timeout=60) as response:
                    return {"status": "completed", "content": response.read(), "ext": ".png", "mime": "image/png"}
            raise ProviderError("图像响应缺少可用结果")
        if kind == "audio":
            payload = {"model": self.config.get("tts_model"), "input": job.get("prompt", ""),
                       "voice": self.config.get("voice", "alloy")}
            request = urllib.request.Request(self.config["tts_endpoint"], data=json.dumps(payload).encode(),
                                             headers={**headers, "Content-Type": "application/json"})
            with urllib.request.urlopen(request, timeout=120) as response:
                return {"status": "completed", "content": response.read(), "ext": ".mp3", "mime": "audio/mpeg"}
        if kind == "video":
            payload = {"model": self.config.get("video_model"), "prompt": self.generation_prompt(job)}
            for key in ("ratio", "duration"):
                if job.get("parameters", {}).get(key):
                    payload[key] = job["parameters"][key]
            reference = self.reference_data_uri(job)
            if reference:
                payload[self.config.get("reference_field", "reference_image")] = reference
            _, data = http_json(self.config["video_endpoint"], payload, headers)
            task_id = get_path(data, self.config.get("task_id_path", "id"))
            if not task_id:
                raise ProviderError("视频响应缺少任务 ID")
            return {"status": "running", "task_id": str(task_id)}
        raise ProviderError("该媒体适配器不支持此任务类型")

    def poll(self, task_id, job=None):
        _, data = http_json(self.config["poll_endpoint"].format(task_id=task_id),
                            headers=self._headers(), timeout=30)
        state = str(get_path(data, self.config.get("status_path", "status"), "")).lower()
        if state in ("succeeded", "success", "completed", "done"):
            url = get_path(data, self.config.get("result_url_path", "url"))
            if not url:
                return {"status": "failed", "error": "完成响应缺少结果 URL"}
            with urllib.request.urlopen(url, timeout=120) as response:
                return {"status": "completed", "content": response.read(), "ext": ".mp4", "mime": "video/mp4"}
        if state in ("failed", "error", "cancelled"):
            return {"status": "failed" if state != "cancelled" else "cancelled",
                    "error": get_path(data, "message", state)}
        return {"status": "running"}
