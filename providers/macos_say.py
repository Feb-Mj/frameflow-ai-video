"""Zero-cost macOS system speech adapter (`say` + `afconvert`)."""
import shutil
import subprocess
import tempfile
from pathlib import Path
from .base import Provider, ProviderError


class MacSayProvider(Provider):
    name = "macos_say"

    def capabilities(self):
        return {"text": False, "image": False, "video": False, "audio": True, "review": False}

    def test_connection(self):
        return {"ok": bool(shutil.which("say") and shutil.which("afconvert"))}

    def submit(self, job, request_id):
        if job.get("kind") != "audio":
            raise ProviderError("macOS say 只支持配音")
        say = shutil.which("say")
        convert = shutil.which("afconvert")
        if not say or not convert:
            raise ProviderError("系统缺少 say 或 afconvert")
        with tempfile.TemporaryDirectory() as temp:
            aiff = Path(temp) / "voice.aiff"
            wav = Path(temp) / "voice.wav"
            command = [say]
            if self.config.get("voice"):
                command += ["-v", self.config["voice"]]
            command += ["-o", str(aiff), job.get("prompt", "")]
            result = subprocess.run(command, capture_output=True, text=True, timeout=120, check=False)
            if result.returncode != 0:
                raise ProviderError("say 合成失败：" + result.stderr[:200])
            result = subprocess.run([convert, "-f", "WAVE", "-d", "LEI16@22050", str(aiff), str(wav)],
                                    capture_output=True, text=True, timeout=120, check=False)
            if result.returncode != 0:
                raise ProviderError("afconvert 转换失败：" + result.stderr[:200])
            return {"status": "completed", "content": wav.read_bytes(), "ext": ".wav", "mime": "audio/wav"}
