"""FFmpeg command assembly and optional local rendering.

No system package is installed by this module. When ffmpeg/ffprobe are absent,
callers get a clear instruction instead of a silent failure.
"""
import json
import os
import shutil
import subprocess
import tempfile
from pathlib import Path

SIZES = {"9:16": (1080, 1920), "16:9": (1920, 1080), "1:1": (1080, 1080)}


def find_binary(name, config=None):
    configured = (config or {}).get(f"{name}_path")
    if configured:
        candidate = Path(configured).expanduser()
        if candidate.is_file() and os.access(candidate, os.X_OK):
            return str(candidate)
    return shutil.which(name)


def _slot_asset(shot, slot):
    asset_id = (shot.get("slots") or {}).get(slot)
    return next((a for a in shot.get("candidates", []) if a["id"] == asset_id), None)


def _subtitle_filter(path):
    escaped = str(path)
    for old, new in (("\\", "\\\\"), (":", "\\:"), ("'", "\\'"), ("[", "\\["), ("]", "\\]"), (",", "\\,"), (";", "\\;")):
        escaped = escaped.replace(old, new)
    return (f"subtitles=filename='{escaped}':"
            "force_style='FontName=PingFang SC,FontSize=20,PrimaryColour=&H00FFFFFF,"
            "BorderStyle=1,Outline=2,Shadow=0,Alignment=2,MarginV=80'")


def build_command(project, data_dir, output_path, ffmpeg="ffmpeg", subtitles_path=None, verify_files=False):
    """Build a deterministic audio/video command from the active timeline."""
    width, height = SIZES.get(project.get("brief", {}).get("ratio"), SIZES["9:16"])
    shots = [s for s in project.get("shots", []) if not s.get("archived")]
    if not shots:
        raise ValueError("没有可渲染的镜头")
    total_duration = round(sum(max(0.1, float(s.get("duration", 1))) for s in shots), 3)
    inputs = []
    filters = []
    voice_labels = []
    input_index = 0

    for index, shot in enumerate(shots):
        duration = max(0.1, float(shot.get("duration", 1)))
        picture = _slot_asset(shot, "clip") or _slot_asset(shot, "keyframe")
        if not picture:
            raise ValueError(f"镜头「{shot.get('title')}」缺少画面")
        picture_path = Path(data_dir) / "media" / picture["file"]
        if verify_files and not picture_path.is_file():
            raise ValueError(f"镜头「{shot.get('title')}」的画面素材文件缺失：{picture['file']}")
        video_input = input_index
        input_index += 1
        if picture.get("mime", "").startswith("image/"):
            # Explicit 30fps matches zoompan fps=30 so still shots keep exact duration.
            inputs += ["-loop", "1", "-framerate", "30", "-t", str(duration), "-i", str(picture_path)]
            filters.append(
                f"[{video_input}:v]scale={width}:{height}:force_original_aspect_ratio=increase,"
                f"crop={width}:{height},setsar=1,"
                f"zoompan=z='min(zoom+0.0004,1.05)':x='iw/2-(iw/zoom/2)':"
                f"y='ih/2-(ih/zoom/2)':d=1:s={width}x{height}:fps=30,"
                f"trim=duration={duration},setpts=PTS-STARTPTS[v{index}]"
            )
        else:
            inputs += ["-stream_loop", "-1", "-t", str(duration), "-i", str(picture_path)]
            filters.append(
                f"[{video_input}:v]trim=duration={duration},setpts=PTS-STARTPTS,"
                f"scale={width}:{height}:force_original_aspect_ratio=decrease,"
                f"pad={width}:{height}:(ow-iw)/2:(oh-ih)/2,setsar=1,fps=30[v{index}]"
            )

        voice = _slot_asset(shot, "voice")
        audio_input = input_index
        input_index += 1
        if voice:
            voice_path = Path(data_dir) / "media" / voice["file"]
            if verify_files and not voice_path.is_file():
                raise ValueError(f"镜头「{shot.get('title')}」的配音文件缺失：{voice['file']}")
            inputs += ["-i", str(voice_path)]
            filters.append(
                f"[{audio_input}:a]aresample=48000,aformat=sample_fmts=fltp:channel_layouts=stereo,"
                f"apad,atrim=duration={duration},asetpts=PTS-STARTPTS[a{index}]"
            )
        else:
            # Explicit silence keeps later narration aligned to its shot.
            inputs += ["-f", "lavfi", "-t", str(duration), "-i", "anullsrc=r=48000:cl=stereo"]
            filters.append(
                f"[{audio_input}:a]atrim=duration={duration},asetpts=PTS-STARTPTS[a{index}]"
            )
        voice_labels.append(f"[a{index}]")

    concat_audio = "".join(voice_labels) + f"concat=n={len(shots)}:v=0:a=1[voice]"
    filters.append(concat_audio)
    audio_out = "voice"
    bgm = project.get("bgm_asset")
    if bgm:
        bgm_path = Path(data_dir) / "media" / bgm["file"]
        if verify_files and not bgm_path.is_file():
            raise ValueError(f"背景音乐文件缺失：{bgm['file']}")
        bgm_input = input_index
        inputs += ["-stream_loop", "-1", "-t", str(total_duration), "-i", str(bgm_path)]
        filters.append(
            f"[{bgm_input}:a]aresample=48000,aformat=sample_fmts=fltp:channel_layouts=stereo,"
            f"volume=0.18,atrim=duration={total_duration},asetpts=PTS-STARTPTS[bgm]"
        )
        filters.append("[voice][bgm]amix=inputs=2:duration=first:dropout_transition=0:normalize=0,"
                       "alimiter=limit=0.95[aout]")
        audio_out = "aout"

    concat_video = "".join(f"[v{i}]" for i in range(len(shots))) + f"concat=n={len(shots)}:v=1:a=0[vconcat]"
    filters.append(concat_video)
    if subtitles_path:
        filters.append(f"[vconcat]{_subtitle_filter(subtitles_path)}[vout]")
    else:
        filters.append("[vconcat]null[vout]")

    command = [ffmpeg, "-y", *inputs, "-filter_complex", ";".join(filters),
               "-map", "[vout]", "-map", f"[{audio_out}]",
               "-c:v", "libx264", "-preset", "medium", "-crf", "20",
               "-pix_fmt", "yuv420p", "-c:a", "aac", "-b:a", "192k", "-ar", "48000",
               "-t", str(total_duration), "-movflags", "+faststart", str(output_path)]
    return command


def _srt(project):
    def stamp(seconds):
        ms = round(seconds * 1000)
        return f"{ms//3600000:02}:{ms//60000%60:02}:{ms//1000%60:02},{ms%1000:03}"

    cursor = 0
    rows = []
    for shot in project.get("shots", []):
        if shot.get("archived"):
            continue
        duration = float(shot.get("duration", 1))
        narration = (shot.get("narration") or "").strip()
        if narration:
            rows.append(f"{len(rows)+1}\n{stamp(cursor)} --> {stamp(cursor+duration)}\n{narration}")
        cursor += duration
    return "\n\n".join(rows) + ("\n" if rows else "")


def render_project(project, data_dir, output_path, config=None):
    config = config or {}
    ffmpeg = find_binary("ffmpeg", config)
    ffprobe = find_binary("ffprobe", config)
    if not ffmpeg or not ffprobe:
        return {"ok": False, "error": "未检测到 ffmpeg/ffprobe。请安装后将路径填入 config.local.json 的 ffmpeg_path/ffprobe_path。"}
    output_path = Path(output_path)
    output_path.parent.mkdir(parents=True, exist_ok=True)
    subtitle_path = None
    try:
        if config.get("burn_subtitles", True) and _srt(project).strip():
            with tempfile.NamedTemporaryFile("w", encoding="utf-8", suffix=".srt",
                                             dir=output_path.parent, delete=False) as handle:
                handle.write(_srt(project))
                subtitle_path = Path(handle.name)
        command = build_command(project, data_dir, output_path, ffmpeg, subtitle_path, verify_files=True)
        result = subprocess.run(command, capture_output=True, text=True, timeout=1800, check=False)
        if result.returncode != 0:
            return {"ok": False, "error": result.stderr[-2000:]}
        probe = subprocess.run(
            [ffprobe, "-v", "error", "-show_entries", "format=duration:stream=codec_type,width,height",
             "-of", "json", str(output_path)], capture_output=True, text=True, check=False)
        metadata = {}
        if probe.returncode == 0:
            metadata = json.loads(probe.stdout)
        streams = metadata.get("streams", [])
        return {"ok": True, "path": str(output_path),
                "duration": metadata.get("format", {}).get("duration"),
                "has_video": any(s.get("codec_type") == "video" for s in streams),
                "has_audio": any(s.get("codec_type") == "audio" for s in streams)}
    except (OSError, subprocess.SubprocessError, ValueError, json.JSONDecodeError) as error:
        return {"ok": False, "error": str(error)}
    finally:
        if subtitle_path:
            subtitle_path.unlink(missing_ok=True)
