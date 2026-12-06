"""OpenAI-compatible chat/image provider using only urllib."""
import base64
import urllib.parse
import urllib.request
from .base import Provider, ProviderError, http_json, secret


class OpenAICompatProvider(Provider):
    name = "openai_compat"

    def capabilities(self):
        return {"text": True, "image": True, "video": False, "audio": False, "review": True}

    def _endpoint(self):
        return (self.config.get("endpoint") or "").rstrip("/")

    def _local(self):
        host = urllib.parse.urlparse(self._endpoint()).hostname or ""
        return host in ("127.0.0.1", "localhost", "::1")

    def _headers(self):
        key = secret(self.config.get("key_ref"))
        if not key:
            if self._local():
                return {}
            raise ProviderError("凭据未就绪：请用 server.py --set-key 配置")
        return {"Authorization": "Bearer " + key}

    def test_connection(self):
        if not self._endpoint():
            raise ProviderError("未配置 endpoint")
        status, _ = http_json(self._endpoint() + "/models", headers=self._headers(), timeout=15)
        return {"ok": status == 200}

    def submit(self, job, request_id):
        kind = job.get("kind")
        headers = self._headers()
        model = self.config.get("model") or job.get("model")
        if kind in ("text", "review"):
            if kind == "review":
                content = [{"type": "text", "text": job.get("prompt", "")}]
                reference = self.reference_data_uri(job)
                if reference:
                    content.append({"type": "image_url", "image_url": {"url": reference}})
                user_content = content
            else:
                user_content = job.get("prompt", "")
            payload = {"model": model, "messages": [
                {"role": "system", "content": "你是视频制作助手。严格按用户要求输出，不添加寒暄。"},
                {"role": "user", "content": user_content},
            ]}
            _, data = http_json(self._endpoint() + "/chat/completions", payload, headers)
            text = data.get("choices", [{}])[0].get("message", {}).get("content", "")
            if not text:
                raise ProviderError("供应商未返回文本")
            return {"status": "completed", "text": text}
        if kind == "image":
            payload = {"model": model, "prompt": self.generation_prompt(job), "n": 1}
            if job.get("seed") is not None:
                payload["seed"] = job["seed"]
            _, data = http_json(self._endpoint() + "/images/generations", payload, headers)
            item = (data.get("data") or [{}])[0]
            if item.get("b64_json"):
                return {"status": "completed", "content": base64.b64decode(item["b64_json"]),
                        "ext": ".png", "mime": "image/png"}
            if item.get("url"):
                with urllib.request.urlopen(item["url"], timeout=60) as response:
                    return {"status": "completed", "content": response.read(),
                            "ext": ".png", "mime": "image/png"}
            raise ProviderError("图像响应缺少 b64_json/url")
        raise ProviderError("该 OpenAI 兼容适配器不支持此任务类型")
