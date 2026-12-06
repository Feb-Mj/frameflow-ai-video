"""Zero-cost macOS system speech adapter (`say` + `afconvert`)."""
import re
import shutil
import subprocess
import tempfile
from pathlib import Path
from .base import PreSubmitError, Provider, ProviderError


class MacSayProvider(Provider):
    name = "macos_say"

    def capabilities(self):
        return {"text": False, "image": False, "video": False, "audio": True, "review": False}

    def list_models(self):
        say = shutil.which("say")
        if not say:
            return []
        try:
            result = subprocess.run([say, "-v", "?"], capture_output=True, text=True, timeout=10, check=False)
        except (OSError, subprocess.SubprocessError):
            return []
        if result.returncode != 0:
            return []
        zh_voices = []
        other_voices = []
        for line in result.stdout.splitlines():
            match = re.match(r"^\s*(.+?)\s+([a-z]{2}[_-][A-Za-z]{2,4})\s+#", line)
            if not match:
                continue
            voice = match.group(1).strip()
            locale = match.group(2)
            target = zh_voices if locale.lower().startswith("zh") else other_voices
            if voice and voice not in target and voice not in zh_voices and voice not in other_voices:
                target.append(voice)
        return zh_voices + other_voices

    def test_connection(self):
        if not (shutil.which("say") and shutil.which("afconvert")):
            raise PreSubmitError("当前系统缺少 say 或 afconvert，无法使用 macOS 系统语音")
        voices = self.list_models()
        voice = str(self.config.get("voice") or self.config.get("model") or "").strip()
        if voice and voice not in ("default", "system") and voices:
            matched = (voice in voices) or any(v.split(" (", 1)[0].strip() == voice for v in voices)
            if not matched:
                raise ProviderError(f"本机未安装音色「{voice}」，可点击扫描系统音色重新选择")
        return {"ok": True, "models": voices}

    def submit(self, job, request_id):
        if job.get("kind") != "audio":
            raise PreSubmitError("macOS say 只支持配音")
        say = shutil.which("say")
        convert = shutil.which("afconvert")
        if not say or not convert:
            raise PreSubmitError("系统缺少 say 或 afconvert")
        with tempfile.TemporaryDirectory() as temp:
            aiff = Path(temp) / "voice.aiff"
            wav = Path(temp) / "voice.wav"
            command = [say]
            voice = str(self.config.get("voice") or job.get("model") or self.config.get("model") or "").strip()
            if voice and voice not in ("default", "system"):
                command += ["-v", voice]
            command += ["-o", str(aiff), job.get("prompt", "")]
            result = subprocess.run(command, capture_output=True, text=True, timeout=120, check=False)
            if result.returncode != 0:
                raise ProviderError("say 合成失败：" + result.stderr[:200])
            result = subprocess.run([convert, "-f", "WAVE", "-d", "LEI16@22050", str(aiff), str(wav)],
                                    capture_output=True, text=True, timeout=120, check=False)
            if result.returncode != 0:
                raise ProviderError("afconvert 转换失败：" + result.stderr[:200])
            return {"status": "completed", "content": wav.read_bytes(), "ext": ".wav", "mime": "audio/wav",
                    "cost_status": "confirmed", "actual_cost_cents": 0}
