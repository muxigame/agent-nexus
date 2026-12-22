# Audio previews over MCP

Use the same authenticated gateway and device selection as for other file
tools. Call `view_audio(path, start_seconds=0, seconds=8, workdir=None)` on a
device that advertises it. The gateway returns standard MCP `AudioContent`
(`audio/wav`) plus timestamps and a `next_start_seconds` continuation offset.
A missing continuation means the preview reached the end. A client that does
not implement audio blocks may show only text.

This is a preview, not streaming or transcription. PCM WAV is supported on all
devices. The desktop device plugin also bundles a pinned PyAV/FFmpeg decoder for
MP3, AAC/ALAC in M4A, and Vorbis/Opus in Ogg. Audio-only, mono/stereo 8-96 kHz
compressed input is decoded into mono, 16 kHz PCM WAV. Video, other streams
(including cover art), and externally referenced media are refused. Android
retains PCM WAV support and reports the compressed decoder unavailable.

A reply contains at most eight seconds or 256 KiB. Long PCM WAVs (up to
256 MiB) remain on the device. Compressed sources are limited to 8 MiB and a
120-second preview start window. For accurate offsets across encoders, the
compressed decoder counts actual output samples from the start rather than
trusting file durations; pagination does not use approximate container seeking.
The worker has a fixed wall-time limit and rejects oversize packets/frames.
No FFmpeg executable on PATH, public URL, media token, or cached copy is needed.
Preview requests honor the device's existing allowed roots.
