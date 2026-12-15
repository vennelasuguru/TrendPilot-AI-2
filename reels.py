"""Local, low-resource Reel generation helpers using Pillow and FFmpeg."""

from __future__ import annotations

import base64
import math
import json
import os
import re
import shutil
import struct
import subprocess
import textwrap
import wave
import platform
import tempfile
import time
from pathlib import Path

from PIL import Image, ImageDraw, ImageFont
from imagegen import create_post_image


REEL_SECONDS = 8
REEL_WIDTH = 1080
REEL_HEIGHT = 1920
FPS = 24


def hardware_report(output_dir=None) -> dict:
    """Report capacity without importing a GPU framework or loading models."""
    total_ram = available_ram = None
    try:
        import ctypes
        class Status(ctypes.Structure):
            _fields_ = [("length", ctypes.c_ulong), ("load", ctypes.c_ulong),
                        ("total", ctypes.c_ulonglong), ("available", ctypes.c_ulonglong),
                        ("page_total", ctypes.c_ulonglong), ("page_available", ctypes.c_ulonglong),
                        ("virtual_total", ctypes.c_ulonglong), ("virtual_available", ctypes.c_ulonglong),
                        ("extended", ctypes.c_ulonglong)]
        status = Status(); status.length = ctypes.sizeof(status)
        if ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(status)):
            total_ram, available_ram = status.total, status.available
    except (AttributeError, OSError):
        pass
    try:
        disk_path = Path(output_dir or Path.cwd())
        while not disk_path.exists() and disk_path != disk_path.parent:
            disk_path = disk_path.parent
        disk_free = shutil.disk_usage(disk_path).free
    except OSError:
        disk_free = None
    gpu = "Not detected"
    powershell = shutil.which("powershell.exe") or shutil.which("powershell")
    if powershell:
        try:
            result = subprocess.run([powershell, "-NoProfile", "-Command",
                                     "(Get-CimInstance Win32_VideoController | Select-Object -ExpandProperty Name) -join '; '"],
                                    capture_output=True, text=True, timeout=8, check=False)
            if result.returncode == 0 and result.stdout.strip():
                gpu = result.stdout.strip()[:300]
        except (OSError, subprocess.SubprocessError):
            pass
    nvidia_smi = shutil.which("nvidia-smi")
    vram = None
    cuda = False
    if nvidia_smi:
        try:
            result = subprocess.run([nvidia_smi, "--query-gpu=name,memory.total", "--format=csv,noheader,nounits"],
                                    capture_output=True, text=True, timeout=8, check=False)
            if result.returncode == 0 and result.stdout.strip():
                gpu = result.stdout.strip()[:300]
                cuda = True
                first = result.stdout.splitlines()[0].split(",")
                if len(first) > 1:
                    vram = int(first[1].strip()) * 1024 * 1024
        except (OSError, ValueError, subprocess.SubprocessError):
            pass
    return {"platform": platform.platform(), "ram_total_bytes": total_ram,
            "ram_available_bytes": available_ram, "gpu": gpu, "vram_bytes": vram,
            "cuda_available": cuda,
            "disk_free_bytes": disk_free,
            "candidate_model": "CogVideoX-2B (FP16, Apache-2.0)",
            "model_memory_estimate_bytes": 4_000_000_000,
            "model_memory_estimate_note": "Approximate 2B FP16 weights only; runtime needs additional RAM/VRAM and is not estimated here.",
            "model_load_allowed": False,
            "local_video_model": "disabled: Wan2.1 is run only in the interactive Colab notebook"}


def select_video_provider(report=None) -> str:
    """Use only local FFmpeg composition with the existing FLUX image provider."""
    return "verified_free_ai_video"


def generate_reel_assets(topic: str, source: str = "") -> dict:
    """Create single-topic editorial copy locally without calling paid text APIs."""
    topic = re.sub(r"\s+", " ", str(topic or "")).strip(" .\t\r\n")
    if not topic:
        raise ValueError("A trending topic is required to generate a Reel.")
    words = re.findall(r"[\w]+", topic, flags=re.UNICODE)
    stopwords = {"the", "and", "for", "with", "from", "into", "after", "before", "about",
                 "new", "says", "said", "will", "has", "have", "its", "their", "this", "that"}
    hashtags = list(dict.fromkeys(
        re.sub(r"[^A-Za-z0-9_]", "", word).title()
        for word in words if len(word) > 2 and word.casefold() not in stopwords
    ))[:5]
    if not hashtags:
        hashtags = ["Trending"]
    spoken_topic = " ".join(topic.split()[:12]).rstrip(".,;:")
    topic_lower = topic.casefold()
    if any(term in topic_lower for term in ("launch", "launches", "launched", "introduces", "unveils")):
        next_detail = "The key detail is what it adds for users and how it compares with existing options."
    elif any(term in topic_lower for term in ("ban", "bans", "rule", "rules", "policy", "regulation")):
        next_detail = "The key questions are who the change covers and how it will be applied."
    elif any(term in topic_lower for term in ("breach", "vulnerability", "security", "outage", "attack")):
        next_detail = "The next details to follow are who may be affected and what response follows."
    elif any(term in topic_lower for term in ("update", "release", "version", "feature")):
        next_detail = "Look for the changes users will notice and what they make possible."
    else:
        next_detail = "Follow the confirmed details to see who is affected and what happens next."
    narration = f"{spoken_topic}. {next_detail}"
    framings = [
        "documentary establishing view with a clear central subject",
        "closer editorial detail of the same story subject",
        "real-world context of the same story subject",
        "distinct closing view of the same story subject",
    ]
    scenes = [{
        "description": f"{framing}; topic: {topic}",
        "image_prompt": (
            f"{framing}. Show only the subject and context of this one story: {topic}. "
            "Specific, photorealistic editorial news photography; no unrelated topics. "
            "Visuals only: no text, words, letters, numbers, labels, signs, logos, or watermarks."
        ),
    } for index, framing in enumerate(framings)]
    return {
        "title": topic[:100],
        "hook": topic[:70],
        "narration": narration,
        "scenes": scenes,
        "video_prompt": f"Four original FLUX editorial images and local animated composition about: {topic}",
        "caption": f"{topic}. Here is what changed and what to watch next.",
        "hashtags": hashtags,
    }


def ffmpeg_tools() -> tuple[str, str]:
    configured = os.getenv("FFMPEG_PATH", "").strip()
    ffmpeg = configured or shutil.which("ffmpeg")
    if not ffmpeg:
        raise RuntimeError(
            "FFmpeg is not installed. Install the free FFmpeg build and add its bin folder to PATH, "
            "or set FFMPEG_PATH in .env before importing Reels."
        )
    ffmpeg_path = Path(ffmpeg)
    ffprobe = shutil.which("ffprobe")
    sibling = ffmpeg_path.with_name("ffprobe.exe" if os.name == "nt" else "ffprobe")
    ffprobe = ffprobe or (str(sibling) if sibling.is_file() else "")
    if not ffprobe:
        raise RuntimeError("FFprobe was not found beside FFmpeg; install the complete FFmpeg build.")
    return str(ffmpeg), ffprobe


def offline_voiceover_available() -> bool:
    """Check that either local SAPI or FFmpeg's Flite filter can synthesize speech."""
    if os.name == "nt" and (shutil.which("powershell.exe") or shutil.which("powershell")):
        return True
    try:
        ffmpeg, _ = ffmpeg_tools()
        result = subprocess.run([ffmpeg, "-hide_banner", "-filters"],
                                capture_output=True, text=True, timeout=15, check=False)
        return result.returncode == 0 and " flite " in result.stdout
    except (OSError, RuntimeError, subprocess.SubprocessError):
        return False


def validate_video(path: str | Path, require_audio: bool = False) -> dict:
    """Reject invalid generated MP4s that do not match the vertical 8-second target."""
    video = Path(path)
    if video.suffix.casefold() != ".mp4" or not video.is_file() or video.stat().st_size < 128:
        raise ValueError("Generated MP4 is missing or invalid.")
    with video.open("rb") as stream:
        header = stream.read(12)
    if len(header) < 12 or header[4:8] != b"ftyp":
        raise ValueError("The generated file is not a valid MP4 container.")
    ffmpeg, ffprobe = ffmpeg_tools()
    result = subprocess.run(
        [ffprobe, "-v", "error", "-show_entries", "format=duration:stream=codec_type,width,height",
         "-of", "json", str(video)],
        capture_output=True, text=True, timeout=30, check=False,
    )
    if result.returncode:
        raise ValueError("FFprobe could not read this MP4 file.")
    try:
        data = json.loads(result.stdout)
        stream = next(row for row in data.get("streams", []) if row.get("codec_type") == "video")
        has_audio = any(row.get("codec_type") == "audio" for row in data.get("streams", []))
        duration = float(data["format"]["duration"])
        width, height = int(stream["width"]), int(stream["height"])
    except (ValueError, TypeError, KeyError, StopIteration) as exc:
        raise ValueError("MP4 video metadata is missing or invalid.") from exc
    if (width, height) != (REEL_WIDTH, REEL_HEIGHT):
        raise ValueError("Generated video is not 1080 × 1920 (9:16).")
    if require_audio and not has_audio:
        raise ValueError("The final Reel has no voiceover and background music audio stream.")
    if not 7.99 <= duration <= 8.01:
        raise ValueError("Generated video is not 8 seconds long.")
    decoded = subprocess.run(
        [ffmpeg, "-v", "error", "-i", str(video), "-f", "null", "-"],
        capture_output=True, text=True, timeout=90, check=False,
    )
    if decoded.returncode:
        raise ValueError("FFmpeg could not decode the complete MP4 video.")
    moving = subprocess.run(
        [ffmpeg, "-v", "error", "-i", str(video),
         "-vf", "select=eq(n\\,0)+eq(n\\,64)+eq(n\\,127)", "-fps_mode", "passthrough", "-f", "framemd5", "-"],
        capture_output=True, text=True, timeout=90, check=False,
    )
    frame_hashes = [line.rsplit(",", 1)[-1].strip() for line in moving.stdout.splitlines()
                    if line.strip() and not line.lstrip().startswith("#")]
    if moving.returncode or len(frame_hashes) < 2 or len(set(frame_hashes)) < 2:
        raise ValueError("The MP4 does not contain verified moving video frames.")
    return {"duration": duration, "width": width, "height": height, "audio": has_audio}


def create_thumbnail(video_path: str | Path, output_path: str | Path) -> Path:
    """Extract a real frame from a validated Reel for the review card."""
    ffmpeg, _ = ffmpeg_tools()
    output = Path(output_path)
    output.parent.mkdir(parents=True, exist_ok=True)
    result = subprocess.run(
        [ffmpeg, "-y", "-ss", "1", "-i", str(video_path), "-frames:v", "1",
         "-vf", "scale=540:-2", "-q:v", "3", str(output)],
        capture_output=True, text=True, timeout=60, check=False,
    )
    if result.returncode or not output.is_file() or output.stat().st_size < 128:
        raise RuntimeError("FFmpeg could not extract a Reel thumbnail. " + (result.stderr or "")[-500:])
    return output


def generate_voiceover(text: str, output_path: str | Path) -> Path:
    """Synthesize English narration locally; never use a paid cloud TTS service."""
    text = str(text or "").strip()
    if not text:
        raise ValueError("Voiceover narration cannot be empty.")
    output = Path(output_path).resolve()
    output.parent.mkdir(parents=True, exist_ok=True)
    encoded = base64.b64encode(text.encode("utf-8")).decode("ascii")
    escaped_path = str(output).replace("'", "''")
    powershell = shutil.which("powershell.exe") or shutil.which("powershell") if os.name == "nt" else None
    if powershell:
        script = (
            "$v = New-Object -ComObject SAPI.SpVoice; "
            "$en = $v.GetVoices('Language=409').Item(0); if($en){$v.Voice=$en}; "
            "$v.Rate = 1; $v.Volume = 100; "
            "$f = New-Object -ComObject SAPI.SpFileStream; "
            f"$f.Open('{escaped_path}',3,$false); $v.AudioOutputStream=$f; "
            f"$t = [Text.Encoding]::UTF8.GetString([Convert]::FromBase64String('{encoded}')); "
            "$null = $v.Speak($t); $f.Close(); $v.AudioOutputStream=$null; "
            "$f=$null; $v=$null"
        )
        try:
            result = subprocess.run(
                [powershell, "-NoProfile", "-NonInteractive", "-Command", script],
                capture_output=True, text=True, timeout=45, check=False,
            )
            if not result.returncode and output.is_file() and output.stat().st_size >= 128:
                return output
        except (OSError, subprocess.SubprocessError):
            pass
        output.unlink(missing_ok=True)

    # FFmpeg's bundled Flite voice is an offline fallback when SAPI is absent or blocked.
    ffmpeg, _ = ffmpeg_tools()
    text_file = output.with_suffix(".txt")
    text_file.write_text(text, encoding="utf-8")
    filter_path = str(text_file.resolve()).replace("\\", "/").replace(":", r"\:").replace("'", r"\'")
    result = subprocess.run(
        [ffmpeg, "-y", "-f", "lavfi", "-i", f"flite=textfile='{filter_path}':voice=kal",
         "-c:a", "pcm_s16le", str(output)],
        capture_output=True, text=True, timeout=60, check=False,
    )
    if result.returncode or not output.is_file() or output.stat().st_size < 128:
        raise RuntimeError("Offline English voice synthesis failed. " + (result.stderr or "").strip()[-500:])
    return output


def wav_duration(path: str | Path) -> float:
    with wave.open(str(path), "rb") as audio:
        return audio.getnframes() / float(audio.getframerate())


def write_subtitles(text: str, output_path: str | Path, duration: float = 8.0) -> Path:
    """Time compact subtitle cues to estimated spoken syllables and punctuation pauses."""
    words = text.split()
    if not words:
        raise ValueError("Narration is empty; subtitles cannot be generated.")
    groups = []
    line = []
    for word in words:
        candidate = " ".join((*line, word))
        if line and (len(line) >= 4 or len(candidate) > 32):
            groups.append(" ".join(line))
            line = [word]
        else:
            line.append(word)
        if word.endswith((".", "!", "?", ",", ";", ":")):
            groups.append(" ".join(line))
            line = []
    if line:
        groups.append(" ".join(line))
    def speech_weight(group):
        weight = 0.0
        for token in group.split():
            word = re.sub(r"[^A-Za-z]", "", token).casefold()
            weight += max(1, len(re.findall(r"[aeiouy]+", word)))
            if token.endswith((".", "!", "?")):
                weight += 0.7
            elif token.endswith((",", ";", ":")):
                weight += 0.35
        return weight

    weights = [speech_weight(group) for group in groups]
    total_weight = sum(weights) or 1.0
    cursor = 0.0
    rows = []
    for index, (group, weight) in enumerate(zip(groups, weights), start=1):
        start = cursor
        cursor += duration * weight / total_weight
        end = min(duration, cursor)
        rows.append(f"{index}\n{_srt_time(start)} --> {_srt_time(end)}\n{textwrap.fill(group, width=32)}")
    path = Path(output_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("\n\n".join(rows) + "\n", encoding="utf-8-sig")
    return path


def _srt_time(value: float) -> str:
    millis = max(0, int(round(value * 1000)))
    hours, millis = divmod(millis, 3_600_000)
    minutes, millis = divmod(millis, 60_000)
    seconds, millis = divmod(millis, 1000)
    return f"{hours:02d}:{minutes:02d}:{seconds:02d},{millis:03d}"


def _font(size: int):
    for name in ("C:/Windows/Fonts/arial.ttf", "arial.ttf", "DejaVuSans.ttf"):
        try:
            return ImageFont.truetype(name, size)
        except OSError:
            pass
    return ImageFont.load_default()


def render_scene_card(topic: str, scene: dict, index: int, output_path: str | Path) -> Path:
    """Draw an original technology scene plate locally; no stock or model assets."""
    image = Image.new("RGB", (REEL_WIDTH, REEL_HEIGHT), "#0b1020")
    draw = ImageDraw.Draw(image)
    for y in range(REEL_HEIGHT):
        ratio = y / REEL_HEIGHT
        draw.line((0, y, REEL_WIDTH, y), fill=(10, int(18 + 14*ratio), int(36 + 30*ratio)))
    accent = (75, 229, 205)
    draw.ellipse((485, -80, 850, 285), outline=(30, 91, 119), width=4)
    draw.ellipse((525, -40, 810, 245), outline=(24, 67, 96), width=2)
    for x in range(45, REEL_WIDTH, 45):
        draw.line((x, 245, x, 1060), fill=(19, 39, 61), width=1)
    draw.rounded_rectangle((54, 100, 242, 151), radius=18, fill=(17, 42, 58))
    draw.text((73, 116), f"TECH BRIEF  /  0{index+1}", font=_font(17), fill=accent)
    headline = str(scene.get("on_screen_text") or topic)[:100]
    y = 390
    for line in textwrap.wrap(headline, width=22)[:4]:
        draw.text((56, y), line, font=_font(46), fill=(245, 249, 255), stroke_width=1, stroke_fill=(10, 18, 36))
        y += 65
    for line in textwrap.wrap(str(scene.get("description") or topic), width=40)[:3]:
        draw.text((58, y + 24), line, font=_font(22), fill=(170, 190, 211))
        y += 34
    seed = sum(ord(char) for char in f"{topic}-{index}")
    points = [(70 + (seed * (n + 3) % 570), 950 + n * 32) for n in range(5)]
    for a, b in zip(points, points[1:]):
        draw.line((a, b), fill=(39, 145, 178), width=5)
    for x, yy in points:
        draw.ellipse((x-10, yy-10, x+10, yy+10), fill=accent)
    draw.text((56, 1185), "TRENDPILOT  /  TECHNOLOGY, EXPLAINED", font=_font(16), fill=(137, 165, 189))
    path = Path(output_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    image.save(path, "PNG", optimize=True)
    return path


def create_motion_video(topic: str, scenes: list[dict], output_path: str | Path) -> Path:
    """Animate exactly four FLUX images into an 8-second vertical Reel."""
    ffmpeg, _ = ffmpeg_tools()
    if len(scenes) != 4:
        raise ValueError("A Reel must contain exactly four topic-specific image scenes.")
    images = [Path(scene.get("image_path") or "") for scene in scenes]
    if any(not path.is_file() for path in images):
        raise ValueError("Every Reel scene must have a generated image file.")
    output = Path(output_path)
    output.parent.mkdir(parents=True, exist_ok=True)
    filters, inputs = [], []
    transition_seconds = 0.2
    scene_frames = math.ceil(
        ((REEL_SECONDS + (len(scenes) - 1) * transition_seconds) / len(scenes)) * FPS
    )
    scene_seconds = scene_frames / FPS
    scene_step = scene_seconds - transition_seconds
    for index, image_path in enumerate(images):
        inputs.extend(["-i", str(image_path)])
        filters.append(
            f"[{index}:v]scale={REEL_WIDTH}:{REEL_HEIGHT}:force_original_aspect_ratio=increase,"
            f"crop={REEL_WIDTH}:{REEL_HEIGHT},"
            f"zoompan=z='min(zoom+0.00045,1.07)':x='iw/2-(iw/zoom/2)':"
            f"y='ih/2-(ih/zoom/2)':d={scene_frames}:s={REEL_WIDTH}x{REEL_HEIGHT}:fps={FPS},"
            "setsar=1,format=yuv420p,settb=AVTB[v{}]".format(index)
        )
    last = "v0"
    for index in range(1, len(scenes)):
        label = f"xf{index}"
        offset = index * scene_step
        filters.append(f"[{last}][v{index}]xfade=transition=fade:duration={transition_seconds}:offset={offset:.6f}[{label}]")
        last = label
    filters.append(f"[{last}]trim=duration={REEL_SECONDS},setpts=PTS-STARTPTS[outv]")
    result = subprocess.run(
        [ffmpeg, "-y", *inputs, "-filter_complex", ";".join(filters),
         "-map", "[outv]", "-an", "-t", str(REEL_SECONDS), "-c:v", "libx264",
         "-crf", "20", "-preset", "ultrafast", "-pix_fmt", "yuv420p",
         "-r", str(FPS), "-movflags", "+faststart", str(output)],
        capture_output=True, text=True, timeout=300, check=False,
    )
    if result.returncode or not output.is_file() or output.stat().st_size < 1024:
        raise RuntimeError("FFmpeg could not create the animated Reel. " + (result.stderr or "")[-900:])
    validate_video(output)
    return output


def generate_background_music(output_path: str | Path, duration: float = REEL_SECONDS) -> Path:
    """Create an original royalty-free ambient music bed locally as PCM WAV."""
    sample_rate = 22050
    frequencies = (130.81, 164.81, 196.00, 261.63)
    output = Path(output_path)
    output.parent.mkdir(parents=True, exist_ok=True)
    with wave.open(str(output), "wb") as audio:
        audio.setnchannels(2)
        audio.setsampwidth(2)
        audio.setframerate(sample_rate)
        chunk = bytearray()
        for frame in range(int(sample_rate * duration)):
            seconds = frame / sample_rate
            fade = min(1.0, seconds / 0.7, max(0.0, (duration - seconds) / 0.9))
            pulse = 0.78 + 0.22 * math.sin(2 * math.pi * 0.25 * seconds)
            sample = sum(math.sin(2 * math.pi * freq * seconds) for freq in frequencies)
            sample = int(max(-1.0, min(1.0, sample * fade * pulse * 0.035)) * 32767)
            chunk.extend(struct.pack("<hh", sample, sample))
            if len(chunk) >= 64 * 1024:
                audio.writeframesraw(chunk)
                chunk.clear()
        if chunk:
            audio.writeframesraw(chunk)
    return output


def process_video(video_path: str | Path, voice_path: str | Path, subtitle_path: str | Path,
                  output_path: str | Path, background_music_path: str | Path | None = None) -> Path:
    ffmpeg, _ = ffmpeg_tools()
    output = Path(output_path)
    output.parent.mkdir(parents=True, exist_ok=True)
    if background_music_path is None:
        background_music_path = generate_background_music(output.parent / "background-music.wav")
    speech_duration = wav_duration(voice_path)
    voice_tempo = max(1.0, speech_duration / REEL_SECONDS)
    srt = str(Path(subtitle_path).resolve()).replace("\\", "/").replace(":", r"\:")
    subtitle_filter = (
        f"subtitles='{srt}':force_style='FontName=Arial,FontSize=8,"
        "PrimaryColour=&H00FFFFFF,BackColour=&H80000000,BorderStyle=3,"
        "Outline=0,Shadow=0,Alignment=2,MarginV=24,MarginL=24,MarginR=24'"
    )
    result = subprocess.run(
        [ffmpeg, "-y", "-i", str(video_path), "-i", str(voice_path), "-i", str(background_music_path),
         "-vf", subtitle_filter,
         "-filter_complex", f"[1:a]atempo={voice_tempo:.5f},loudnorm=I=-16:TP=-1.5:LRA=11,apad=pad_dur=8,atrim=0:8[voice];"
         "[2:a]volume=0.10,atrim=0:8[music];[voice][music]amix=inputs=2:duration=longest:"
         "dropout_transition=0,alimiter=limit=0.95[audio]",
         "-map", "0:v:0", "-map", "[audio]", "-t", "8", "-c:v", "libx264", "-crf", "18",
         "-preset", "ultrafast", "-r", str(FPS), "-c:a", "aac", "-b:a", "128k",
         "-movflags", "+faststart", str(output)],
        capture_output=True, text=True, timeout=300, check=False,
    )
    if result.returncode or not output.is_file() or output.stat().st_size < 1024:
        raise RuntimeError("FFmpeg could not finish the Reel. " + (result.stderr or "")[-700:])
    return output
