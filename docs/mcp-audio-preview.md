# Audio previews over MCP

Use the same authenticated gateway and device selection as for other file
tools. Call `view_audio(path, start_seconds=0, seconds=8, workdir=None)` on a
device that advertises it. The gateway returns standard MCP `AudioContent`
(`audio/wav`) plus timestamps and a `next_start_seconds` continuation offset.
A missing continuation means the preview reached the end. A client that does
not implement audio blocks may show only text.

This is a preview, not streaming or transcription. It accepts uncompressed PCM
WAV, mono/stereo at 8-192 kHz, and reads at most eight seconds or 256 KiB per
call, whichever fits first. Long WAVs stay on the device; request another
bounded excerpt using the same authorized workspace and the returned offset.
MP3/Ogg are not supported in this version. Preview requests honor the device's
existing allowed roots and return no public URL, media token, or cached copy.
