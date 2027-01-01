"""What this computer plays, for the viewers of its screen (docs/design.md §22.13): taken from the system's mix, Opus,
20 ms a packet. Nothing is recorded while nobody listens, and nothing is sent while nothing plays.

Where it comes from: ScreenCaptureKit on macOS (13 or later; the permission is the one for the screen), WASAPI loopback
of the default output on Windows, the monitor of PulseAudio's default output on Linux (PipeWire answers the same).
"""
from __future__ import annotations

import asyncio
import base64
import ctypes
import functools
import logging
import platform
import sys
import threading
import time
from collections.abc import Callable, Iterator

log = logging.getLogger("agent_nexus.desktop")
RATE = 48000
#: samples in a packet: 20 ms
FRAME = 960
BITRATE = 96_000
#: samples this small are silence, and packets of it after which no more are sent
SILENT, SILENT_PACKETS = 3, 25
#: seconds of silence after which the output is looked up again: another one may be the default by now
REOPEN_S = 3.0
#: before the next try, when it could not be opened or broke off
RETRY_S = 3.0


@functools.cache
def available() -> bool:
    if sys.platform == "darwin":
        return int(platform.mac_ver()[0].split(".")[0] or 0) >= 13
    if sys.platform == "win32":
        return True
    try:
        _pulse()
    except OSError:
        return False
    return True


def message(number: int, packet: bytes) -> dict:
    """A packet as an extension message, where it goes through the viewer's RFB stream."""
    return {"t": "sound", "n": number, "d": base64.b64encode(packet).decode("ascii")}


class Sound:
    """One capture and one encoder for all viewers; used on the event loop."""

    def __init__(self) -> None:
        self.listeners: set[Callable[[int, bytes], None]] = set()
        self.stop: threading.Event | None = None
        #: the last packet's; counts on over a pause, so that none comes twice
        self.number = 0

    def listen(self, play: Callable[[int, bytes], None]) -> Callable[[], None]:
        """``play(number, packet)`` on this loop until the function returned here is called."""
        self.listeners.add(play)
        if self.stop is None:
            self.stop = threading.Event()
            threading.Thread(target=self._run, args=(asyncio.get_running_loop(), self.stop), name="sound", daemon=True).start()

        def leave() -> None:
            self.listeners.discard(play)
            if not self.listeners and self.stop is not None:
                self.stop.set()
                self.stop = None
        return leave

    def _spread(self, stop: threading.Event, number: int, packet: bytes) -> None:
        if not stop.is_set():
            for play in list(self.listeners):
                play(number, packet)

    def _run(self, loop: asyncio.AbstractEventLoop, stop: threading.Event) -> None:
        source = {"darwin": _mac, "win32": _windows}.get(sys.platform, _linux)
        said = ""
        while not stop.is_set():
            try:
                for self.number, packet in packets(source(stop), self.number):
                    loop.call_soon_threadsafe(self._spread, stop, self.number, packet)
            except RuntimeError as exc:  # the loop is closed, or what a source says
                if loop.is_closed():
                    return
                why = str(exc)
            except Exception as exc:
                why = f"{type(exc).__name__}: {exc}"
            else:
                continue
            if why != said:
                said = why
                log.info("remote desktop: no sound from here (%s)", why)
            stop.wait(RETRY_S)


sound = Sound()


def packets(chunks: Iterator[tuple[str, bytes]], number: int = 0) -> Iterator[tuple[int, bytes]]:
    """Opus packets with their numbers, which count on (20 ms each) from ``number`` through what is silent; ``chunks``:
    (PyAV's sample format, stereo samples at RATE), of any length."""
    import av
    encoder = av.CodecContext.create("libopus", "w")
    encoder.sample_rate, encoder.layout, encoder.format, encoder.bit_rate = RATE, "stereo", "s16", BITRATE
    encoder.options = {"application": "audio", "frame_duration": "20"}
    cut = av.AudioResampler(format="s16", layout="stereo", rate=RATE, frame_size=FRAME)
    silent = SILENT_PACKETS
    for kind, data in chunks:
        planar = kind.endswith("p")
        size = av.AudioFormat(kind).bytes
        frame = av.AudioFrame(format=kind, layout="stereo", samples=len(data) // (2 * size))
        frame.sample_rate = RATE
        part = len(data) // len(frame.planes)
        for at, plane in enumerate(frame.planes):
            plane.update(data[at * part:(at + 1) * part] + bytes(plane.buffer_size - part))
        for piece in cut.resample(frame):
            number += 1
            samples = memoryview(piece.planes[0])[:FRAME * 4].cast("B").cast("h")
            silent = silent + 1 if max(samples) <= SILENT and min(samples) >= -SILENT else 0
            if silent <= SILENT_PACKETS:
                piece.pts = None
                for packet in encoder.encode(piece):
                    yield number, bytes(packet)


def _mac(stop: threading.Event) -> Iterator[tuple[str, bytes]]:
    from .sound_mac import chunks
    return chunks(stop)


# --------------------------------------------------------------------------- Windows

def _windows(stop: threading.Event) -> Iterator[tuple[str, bytes]]:
    """IAudioCaptureClient on the default output. While nothing plays it has no packets at all."""
    from ctypes import byref

    from .vnc_dxgi import _call, _check, _guid, _release
    ole32 = ctypes.WinDLL("ole32")
    pointer, number, long = ctypes.c_void_p, ctypes.c_uint32, ctypes.c_int64
    opened: list = []

    def made(what: str, call) -> ctypes.c_void_p:
        out = pointer()
        _check(call(byref(out)), what)
        opened.append(out)
        return out

    started = ole32.CoInitializeEx(None, 0) >= 0
    try:
        devices = made("MMDeviceEnumerator", lambda out: ole32.CoCreateInstance(
            byref(_guid("bcde0395-e52f-467c-8e3d-c4579291692e")), None, 23, byref(_guid("a95664d2-9614-4f35-a746-de8db63617e6")), out))
        device = made("GetDefaultAudioEndpoint", lambda out: _call(devices, 4, (number, number, pointer), 0, 1, out))
        client = made("IAudioClient", lambda out: _call(
            device, 3, (pointer, number, pointer, pointer), byref(_guid("1cb9ad4c-dbfa-4c32-b178-c2f568a703b2")), 23, None, out))
        # WAVEFORMATEX: 16-bit stereo at RATE; the system converts (AUTOCONVERTPCM, SRC_DEFAULT_QUALITY)
        wave = (ctypes.c_char * 18).from_buffer_copy(b"".join(value.to_bytes(size, "little") for value, size in (
            (1, 2), (2, 2), (RATE, 4), (RATE * 4, 4), (4, 2), (16, 2), (0, 2))))
        _check(_call(client, 3, (number, number, long, long, pointer, pointer), 0, 0x88020000, 2_000_000, 0, byref(wave), None),
               "IAudioClient.Initialize")
        capture = made("IAudioCaptureClient", lambda out: _call(
            client, 14, (pointer, pointer), byref(_guid("c8adbd64-e71e-48a0-a4de-185c395cd317")), out))
        _check(_call(client, 10, ()), "IAudioClient.Start")
        try:
            last = time.monotonic()
            data, frames, flags = pointer(), number(), number()
            while not stop.is_set() and time.monotonic() - last < REOPEN_S:
                hr = _call(capture, 3, (pointer,) * 5, byref(data), byref(frames), byref(flags), None, None)
                _check(hr, "IAudioCaptureClient.GetBuffer")
                if not frames.value:
                    time.sleep(0.01)
                    continue
                size = frames.value * 4
                chunk = bytes(size) if flags.value & 2 else ctypes.string_at(data, size)
                _check(_call(capture, 4, (number,), frames), "IAudioCaptureClient.ReleaseBuffer")
                last = time.monotonic()
                yield "s16", chunk
        finally:
            _call(client, 11, ())
    finally:
        for one in reversed(opened):
            _release(one)
        if started:
            ole32.CoUninitialize()


# --------------------------------------------------------------------------- Linux

@functools.cache
def _pulse():
    """libpulse's simple interface: no tool of the distribution's is needed for it."""
    lib = ctypes.CDLL("libpulse-simple.so.0")
    lib.pa_simple_new.restype = ctypes.c_void_p
    lib.pa_simple_new.argtypes = [ctypes.c_char_p, ctypes.c_char_p, ctypes.c_int, ctypes.c_char_p, ctypes.c_char_p,
                                  ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p, ctypes.POINTER(ctypes.c_int)]
    lib.pa_simple_read.argtypes = [ctypes.c_void_p, ctypes.c_void_p, ctypes.c_size_t, ctypes.POINTER(ctypes.c_int)]
    lib.pa_simple_free.argtypes = [ctypes.c_void_p]
    lib.pa_simple_free.restype = None
    return lib


class _Spec(ctypes.Structure):
    _fields_ = [("format", ctypes.c_int), ("rate", ctypes.c_uint32), ("channels", ctypes.c_uint8)]


class _Buffers(ctypes.Structure):
    _fields_ = [(name, ctypes.c_uint32) for name in ("maxlength", "tlength", "prebuf", "minreq", "fragsize")]


def _linux(stop: threading.Event) -> Iterator[tuple[str, bytes]]:
    pulse, error = _pulse(), ctypes.c_int()
    chunk = ctypes.create_string_buffer(FRAME * 4)
    record, s16le, unset = 2, 3, 0xFFFFFFFF
    stream = pulse.pa_simple_new(None, b"Agent Nexus", record, b"@DEFAULT_MONITOR@", b"remote desktop",
                                 ctypes.byref(_Spec(s16le, RATE, 2)), None,
                                 ctypes.byref(_Buffers(unset, unset, unset, unset, len(chunk))), ctypes.byref(error))
    if not stream:
        raise RuntimeError(f"PulseAudio error {error.value}")
    try:
        heard, nothing = time.monotonic(), bytes(len(chunk))
        while not stop.is_set() and time.monotonic() - heard < REOPEN_S:
            if pulse.pa_simple_read(stream, chunk, len(chunk), ctypes.byref(error)) < 0:
                raise RuntimeError(f"PulseAudio error {error.value}")
            if chunk.raw != nothing:
                heard = time.monotonic()
            yield "s16", chunk.raw
    finally:
        pulse.pa_simple_free(stream)
