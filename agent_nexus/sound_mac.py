"""ScreenCaptureKit's sound (sound.py). Its pyobjc package is not among ours: the few signatures that the runtime cannot
tell are given here, and CoreMedia, a C library, is called through ctypes."""
from __future__ import annotations

import ctypes
import threading
from collections.abc import Iterator
from queue import Empty, SimpleQueue

import objc
from Foundation import NSObject

from .sound import RATE

#: SCStreamOutputTypeAudio
AUDIO = 1
KIT: dict = {}
objc.loadBundle("ScreenCaptureKit", KIT, bundle_path="/System/Library/Frameworks/ScreenCaptureKit.framework")


def _answers(*types: bytes) -> dict:
    """The signature of a completion handler that gets these."""
    return {"callable": {"retval": {"type": b"v"}, "arguments": {
        0: {"type": b"^v"}, **{at: {"type": kind} for at, kind in enumerate(types, 1)}}}}


for _class, _selector, _arguments in (
        (b"SCShareableContent", b"getShareableContentWithCompletionHandler:", {2: _answers(b"@", b"@")}),
        (b"SCStream", b"startCaptureWithCompletionHandler:", {2: _answers(b"@")}),
        (b"SCStream", b"stopCaptureWithCompletionHandler:", {2: _answers(b"@")}),
        (b"SCStream", b"addStreamOutput:type:sampleHandlerQueue:error:", {5: {"type_modifier": b"o"}})):
    objc.registerMetaDataForSelector(_class, _selector, {"arguments": _arguments})

_media = ctypes.CDLL("/System/Library/Frameworks/CoreMedia.framework/CoreMedia")
_media.CMSampleBufferGetDataBuffer.restype = ctypes.c_void_p
_media.CMSampleBufferGetDataBuffer.argtypes = [ctypes.c_void_p]
_media.CMBlockBufferGetDataLength.restype = ctypes.c_size_t
_media.CMBlockBufferGetDataLength.argtypes = [ctypes.c_void_p]
_media.CMBlockBufferCopyDataBytes.argtypes = [ctypes.c_void_p, ctypes.c_size_t, ctypes.c_size_t, ctypes.c_void_p]


class _SoundOutput(NSObject):
    """The stream's output and its delegate."""

    def initWithQueue_(self, queue):
        self = objc.super(_SoundOutput, self).init()
        self.queue = queue
        return self

    # the buffer as an address (^v): pyobjc knows no CMSampleBuffer
    @objc.typedSelector(b"v@:@^vq")
    def stream_didOutputSampleBuffer_ofType_(self, _stream, buffer, kind):
        block = _media.CMSampleBufferGetDataBuffer(buffer) if kind == AUDIO and buffer else None
        if block:
            data = ctypes.create_string_buffer(_media.CMBlockBufferGetDataLength(block))
            if _media.CMBlockBufferCopyDataBytes(block, 0, len(data), data) == 0:
                self.queue.put(data.raw)

    @objc.typedSelector(b"v@:@@")
    def stream_didStopWithError_(self, _stream, error):
        self.queue.put(RuntimeError(str(error.localizedDescription()) if error is not None else "the capture stopped"))


def _asked(call) -> list:
    """What ``call(handler)`` hands to its completion handler."""
    answer: SimpleQueue = SimpleQueue()

    def handler(*values):
        answer.put(values)
    call(handler)
    try:
        *values, error = answer.get(timeout=10)
    except Empty:
        raise RuntimeError("ScreenCaptureKit does not answer") from None
    if error is not None:
        raise RuntimeError(str(error.localizedDescription()))
    return values


def chunks(stop: threading.Event) -> Iterator[tuple[str, bytes]]:
    (content,) = _asked(KIT["SCShareableContent"].getShareableContentWithCompletionHandler_)
    displays = content.displays()
    if not displays:
        raise RuntimeError("no display")
    of = KIT["SCContentFilter"].alloc().initWithDisplay_excludingWindows_(displays[0], [])
    how = KIT["SCStreamConfiguration"].alloc().init()
    how.setCapturesAudio_(True)
    how.setSampleRate_(RATE)
    how.setChannelCount_(2)
    how.setWidth_(2)  # the picture comes with it; nobody takes it
    how.setHeight_(2)
    queue: SimpleQueue = SimpleQueue()
    output = _SoundOutput.alloc().initWithQueue_(queue)
    stream = KIT["SCStream"].alloc().initWithFilter_configuration_delegate_(of, how, output)
    added, error = stream.addStreamOutput_type_sampleHandlerQueue_error_(output, AUDIO, None, None)
    if not added:
        raise RuntimeError(str(error))
    _asked(stream.startCaptureWithCompletionHandler_)
    try:
        while not stop.is_set():
            try:
                data = queue.get(timeout=0.5)
            except Empty:
                continue
            if isinstance(data, Exception):
                raise data
            yield "fltp", data
    finally:
        stream.stopCaptureWithCompletionHandler_(lambda _error: None)
