# Audio previews over MCP

Use the same authenticated gateway and device selection as for other file
tools. Call `view_audio(path, start_seconds=0, seconds=8, workdir=None)` on a
device that advertises it. The gateway returns standard MCP `AudioContent`
(`audio/wav`) plus timestamps and a `next_start_seconds` continuation offset.
A null continuation means the preview stops. If `preview_limit_reached` is
true, more decoded audio exists beyond the allowed compressed preview-start
window; otherwise a null continuation indicates end of audio. A client that
does not implement audio blocks may show only text.

This is a preview, not streaming or transcription. PCM WAV is supported on all
devices. The desktop device plugin also bundles a pinned PyAV/FFmpeg decoder for
MP3, AAC/ALAC in M4A, and Vorbis/Opus in Ogg. Audio-only, mono/stereo 8-96 kHz
compressed input is decoded into mono, 16 kHz PCM WAV. Video, other streams
(including cover art), and externally referenced media are refused. Android
retains PCM WAV support and uses the app's system decoder worker for MP3,
AAC in M4A, and Vorbis/Opus in Ogg. Availability depends on the device's
decoders. The Android paths have been exercised in an x86 emulator; signed
ARM64 app execution and playback in the actual ChatGPT/Codex host remain
separate validation steps.

A reply contains at most eight seconds or 256 KiB. Long PCM WAVs (up to
256 MiB) remain on the device. Compressed sources are limited to 8 MiB and a
120-second preview start window. For accurate offsets across encoders, the
compressed decoder counts actual output samples from the start rather than
trusting file durations; pagination does not use approximate container seeking.
The worker has a fixed wall-time limit and rejects oversize packets/frames.
No FFmpeg executable on PATH, public URL, media token, or cached copy is needed.
Preview requests honor the device's existing allowed roots.

## Experimental in-chat player

`gateway.mcp_audio_player` defaults to `false`. If explicitly enabled on a
test gateway, the `play_audio_preview` top-level MCP tool advertises a
sandboxed MCP Apps resource. It takes the caller's existing Workspace handle
and reuses the same device audio preview. The player uses the authorized
tool result already delivered by the host; it has no media URL, fetch,
autoplay, or storage. `view_audio` and `tooluse` are unchanged. If the host
does not deliver audio to the view, it reports that limitation.

To validate the protocol, use the authenticated gateway integration tests.
To validate an actual click, run `python scripts/smoke_mcp_audio_widget.py`
on Windows with Edge. This builds a temporary sandboxed fixture host, loads
synthetic silence, and verifies audio starts and finishes while muted.

A production ChatGPT/Codex check is separate. Register the approved test
gateway in the intended MCP Apps client, refresh discovery, select a
synthetic WAV using `use_device`, and explicitly invoke
`play_audio_preview` with the returned Workspace handle. Confirm the card
appears and pressing Play changes it to Playing and then Finished. If the
host only shows text, check whether it advertised MCP Apps support,
requested the UI resource, and delivered the audio block. Do not enable the
option on production based only on the isolated browser smoke.
