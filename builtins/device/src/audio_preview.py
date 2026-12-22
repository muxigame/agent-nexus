"""Small PCM audio previews for MCP. No public link or server-side audio cache."""
from __future__ import annotations

import base64
import io
import math
import os
import stat
import wave
from pathlib import Path

from fastmcp.tools.base import ToolResult
from mcp_types import AudioContent, TextContent

MAX_CLIP_BYTES = 256 * 1024
MAX_FILE_BYTES = 256 * 1024 * 1024
MAX_SECONDS = 8


class AudioError(ValueError):
    pass


class HeaderBudget:
    def __init__(self, handle):
        self.handle = handle
        self.left = 128
        self.header = True

    def read(self, n):
        if self.header:
            self.left -= 1
            if self.left < 0 or not 0 <= n <= 4096:
                raise AudioError("WAV metadata exceeds the preview budget")
        return self.handle.read(n)

    def seek(self, *args):
        return self.handle.seek(*args)

    def tell(self):
        return self.handle.tell()


def clip(policy, path, workdir, start_seconds, seconds):
    if not (math.isfinite(start_seconds) and start_seconds >= 0
            and math.isfinite(seconds) and 0 < seconds <= MAX_SECONDS):
        raise AudioError("invalid preview range (start_seconds >= 0; seconds within (0, 8])")
    raw = Path(path).expanduser()
    if not raw.is_absolute():
        raw = policy.resolve_cwd(workdir) / raw
    target = policy.resolve_path(str(raw))
    if target.suffix.lower() not in {".wav", ".wave"}:
        raise AudioError("only uncompressed PCM WAV audio is supported")
    before = target.stat()
    if not stat.S_ISREG(before.st_mode) or not 44 <= before.st_size <= MAX_FILE_BYTES:
        raise AudioError("audio file is not regular or exceeds the 256 MiB source limit")
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_BINARY", 0)
    with os.fdopen(os.open(target, flags), "rb") as handle:
        opened = os.fstat(handle.fileno())
        if not stat.S_ISREG(opened.st_mode) or not os.path.samestat(opened, before) or policy.resolve_path(str(raw)) != target:
            raise AudioError("audio path changed while opening")
        reader = HeaderBudget(handle)
        try:
            with wave.open(reader, "rb") as source:
                reader.header = False
                channels, width, rate, frames = source.getparams()[:4]
                if channels not in (1, 2) or width not in (1, 2, 3, 4) or not 8000 <= rate <= 192000 or frames <= 0:
                    raise AudioError("unsupported or empty PCM WAV layout")
                duration = frames / rate
                if start_seconds >= duration:
                    raise AudioError("preview starts past the end of audio")
                position = start_seconds * rate
                nearest = round(position)
                start = nearest if abs(position - nearest) < 1e-7 else int(position)
                start = min(start, frames - 1)
                count = min(frames - start, max(1, int(seconds * rate)), (MAX_CLIP_BYTES - 44) // (channels * width))
                source.setpos(start)
                pcm = source.readframes(count)
                if len(pcm) != count * channels * width:
                    raise AudioError("WAV audio data is truncated")
        except (wave.Error, EOFError) as exc:
            raise AudioError("invalid or unsupported PCM WAV audio") from exc
    result = io.BytesIO()
    with wave.open(result, "wb") as writer:
        writer.setparams((channels, width, rate, count, "NONE", "not compressed"))
        writer.writeframes(pcm)
    end = (start + count) / rate
    end_of_file = start + count == frames
    return result.getvalue(), {"status":"ok", "mime_type":"audio/wav", "duration_seconds":duration,
                               "start_seconds":start / rate, "end_seconds":end,
                               "next_start_seconds":None if end_of_file else end}


def view(policy, path, workdir, start_seconds, seconds):
    try:
        data, info = clip(policy, path, workdir, start_seconds, seconds)
    except AudioError as exc:
        return ToolResult(content=[TextContent(type="text", text=str(exc))], is_error=True)
    except (OSError, ValueError, OverflowError):
        return ToolResult(content=[TextContent(type="text", text="Audio file unavailable or outside allowed roots.")],
                          is_error=True)
    caption = "PCM WAV preview. For more audio, call view_audio for the same file with next_start_seconds."
    if info["next_start_seconds"] is None:
        caption = "PCM WAV preview; end of audio."
    return ToolResult(
        content=[AudioContent(type="audio", data=base64.b64encode(data).decode("ascii"), mimeType="audio/wav"),
                 TextContent(type="text", text=caption)],
        structured_content=info,
    )
