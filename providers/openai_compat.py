"""OpenAI-compatible chat/image/audio provider using only urllib."""
import base64
import json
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


class OpenAICompatProvider(Provider):
    name = "openai_compat"

    def capabilities(self):
        return {"text": True, "image": True, "video": False, "audio": True, "review": True}

    def _endpoint(self):
        return (self.config.get("endpoint") or "").rstrip("/")

    def _local(self):
        host = urllib.parse.urlparse(self._endpoint()).hostname or ""
        return is_local_or_lan_host(host)

    def _headers(self):
        key = resolve_key(self.config)
        if not key:
            if self._local():
                return {}
            raise PreSubmitError("凭据未就绪：请在模型库配置 API Key 或凭据引用")
        return {"Authorization": "Bearer " + key}

    def _ollama_tags(self):
        parsed = urllib.parse.urlparse(self._endpoint())
        if not parsed.scheme or not parsed.netloc:
            return False, []
        path = parsed.path.rstrip("/")
        base_path = path[:-3] if path.endswith("/v1") else ""
        tags_url = f"{parsed.scheme}://{parsed.netloc}{base_path}/api/tags"
        try:
            status, data = http_json(tags_url, headers=self._headers(), timeout=10)
        except ProviderError:
            return False, []
        if status == 200 and isinstance(data, dict) and isinstance(data.get("models"), list):
            ids = []
            for item in data["models"]:
                name = str((item or {}).get("name") or "").strip()
                if name and name not in ids:
                    ids.append(name)
            return True, ids
        return False, []

    def list_models(self):
        if not self._endpoint():
            raise PreSubmitError("未配置服务地址")
        headers = self._headers()
        ids = []
        models_error = None
        try:
            _, data = http_json(self._endpoint() + "/models", headers=headers, timeout=15)
            for item in (data.get("data") or []) if isinstance(data, dict) else []:
                mid = str((item or {}).get("id") or "").strip()
                if mid and mid not in ids:
                    ids.append(mid)
        except ProviderError as error:
            models_error = error
        if not ids and self._local():
            is_ollama, tag_ids = self._ollama_tags()
            if is_ollama:
                return tag_ids
        if models_error:
            raise models_error
        return ids

    def test_connection(self, verify_model=False):
        if not self._endpoint():
            raise PreSubmitError("未配置服务地址")
        headers = self._headers()
        configured = str(self.config.get("model") or "").strip()
        ids = []
        ollama_empty = False
        try:
            status, data = http_json(self._endpoint() + "/models", headers=headers, timeout=15)
            for item in (data.get("data") or []) if isinstance(data, dict) else []:
                mid = str((item or {}).get("id") or "").strip()
                if mid and mid not in ids:
                    ids.append(mid)
        except ProviderError as error:
            msg = str(error)
            if (msg.startswith("HTTP 404:") or msg.startswith("HTTP 405:")) and configured:
                ping = {"model": configured, "messages": [{"role": "user", "content": "hi"}], "max_tokens": 1}
                http_json(self._endpoint() + "/chat/completions", ping, headers, timeout=15)
                return {"ok": True, "models": [], "message": "连接成功（服务不支持 /models 列表，已通过对话探活）"}
            raise ProviderError(redact_secret_text(msg)) from error
        if not ids and self._local():
            is_ollama, tag_ids = self._ollama_tags()
            if is_ollama:
                ids = tag_ids
                ollama_empty = not tag_ids
        if configured:
            if ids and configured not in ids and (configured + ":latest") not in ids:
                raise ProviderError(f"服务已连上，但未找到模型「{configured}」（当前可用 {len(ids)} 个，如：{', '.join(ids[:5])}）")
            if verify_model and ollama_empty:
                raise ProviderError(f"本地 Ollama 已运行，但尚未安装任何模型；请先运行 ollama pull {configured}")
            if not ids and not ollama_empty:
                return {"ok": True, "models": [], "message": "服务可访问（未返回模型列表）"}
        return {"ok": status == 200, "models": ids}

    def _payload(self, job):
        model = (job or {}).get("model") or self.config.get("model")
        if not model:
            raise PreSubmitError("未指定模型 ID")
        params = dict(self.config.get("request_params") or {})
        params.update({"model": model})
        return params

    def _cost_meta(self):
        if self._local():
            return {"cost_status": "confirmed", "actual_cost_cents": 0}
        return {"cost_status": "unknown"}

    def _build_text_prompt(self, job):
        parts = [str(job.get("prompt") or "").strip()]
        params = job.get("parameters") or {}
        brief = params.get("brief")
        if isinstance(brief, dict):
            lines = []
            for label, key in [("视频主题", "topic"), ("目标受众", "audience"), ("视觉风格", "style"),
                               ("固定视觉锚点", "style_anchor"), ("画幅", "ratio"), ("目标时长(秒)", "duration")]:
                val = brief.get(key)
                if val not in (None, ""):
                    lines.append(f"- {label}：{val}")
            if lines:
                parts.append("任务书：\n" + "\n".join(lines))
        if params.get("script"):
            parts.append("已定稿脚本：\n" + str(params["script"]).strip())
        if job.get("kind") == "review":
            review_lines = []
            if params.get("visual"):
                review_lines.append(f"- 分镜画面描述：{params['visual']}")
            if params.get("narration"):
                review_lines.append(f"- 镜头旁白：{params['narration']}")
            if isinstance(params.get("checks"), list) and params["checks"]:
                review_lines.append("- 检查项：" + "、".join(str(c) for c in params["checks"]))
            if review_lines:
                parts.append("核对基准：\n" + "\n".join(review_lines))
        return "\n\n".join(part for part in parts if part)

    def submit(self, job, request_id):
        kind = job.get("kind")
        headers = self._headers()
        cost = self._cost_meta()
        if kind in ("text", "review"):
            prompt_text = self._build_text_prompt(job)
            if kind == "review":
                content = [{"type": "text", "text": prompt_text}]
                reference = self.reference_data_uri(job, images_only=True)
                if reference:
                    content.append({"type": "image_url", "image_url": {"url": reference}})
                user_content = content
            else:
                user_content = prompt_text
            payload = self._payload(job)
            payload["messages"] = [
                {"role": "system", "content": "你是视频制作助手。严格按用户要求输出，不添加寒暄。"},
                {"role": "user", "content": user_content},
            ]
            _, data = http_json(self._endpoint() + "/chat/completions", payload, headers)
            raw_content = data.get("choices", [{}])[0].get("message", {}).get("content", "")
            if isinstance(raw_content, list):
                text = "\n".join(str(part.get("text", "")) for part in raw_content if isinstance(part, dict) and part.get("text")).strip()
            else:
                text = str(raw_content or "").strip()
            if not text:
                raise ProviderError("供应商未返回文本")
            return {"status": "completed", "text": text, **cost}
        if kind == "audio":
            payload = self._payload(job)
            payload.update(input=job.get("prompt", ""), voice=payload.get("voice", "alloy"))
            request = urllib.request.Request(self._endpoint() + "/audio/speech",
                data=json.dumps(payload).encode(), headers={**headers, "Content-Type": "application/json"})
            try:
                with urllib.request.urlopen(request, timeout=120) as response:
                    raw = response.read()
                    ext, mime = detect_media_format(raw, response.headers.get("Content-Type", ""), ".mp3", "audio/mpeg")
                    return {"status": "completed", "content": raw, "ext": ext, "mime": mime, **cost}
            except urllib.error.HTTPError as error:
                raise ProviderError("语音接口 HTTP " + str(error.code)) from error
            except (urllib.error.URLError, TimeoutError, OSError) as error:
                raise ProviderError("语音服务连接失败：" + redact_secret_text(str(error))) from error
        if kind == "image":
            payload = self._payload(job)
            payload.update(prompt=self.generation_prompt(job), n=1)
            if job.get("seed") is not None:
                payload["seed"] = job["seed"]
            _, data = http_json(self._endpoint() + "/images/generations", payload, headers)
            item = (data.get("data") or [{}])[0]
            if item.get("b64_json"):
                raw = base64.b64decode(item["b64_json"])
                ext, mime = detect_media_format(raw, "", ".png", "image/png")
                return {"status": "completed", "content": raw, "ext": ext, "mime": mime, **cost}
            if item.get("url"):
                try:
                    with urllib.request.urlopen(item["url"], timeout=60) as response:
                        raw = response.read()
                        ext, mime = detect_media_format(raw, response.headers.get("Content-Type", ""), ".png", "image/png")
                        return {"status": "completed", "content": raw, "ext": ext, "mime": mime, **cost}
                except (urllib.error.HTTPError, urllib.error.URLError, TimeoutError, OSError) as error:
                    raise ProviderError("下载生成图片失败：" + redact_secret_text(str(error))) from error
            raise ProviderError("图像响应缺少 b64_json/url")
        raise PreSubmitError("该 OpenAI 兼容适配器不支持此任务类型")
