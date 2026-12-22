"""Dedicated, in-memory PyAV preview worker. No path arguments or external media IO."""
import io
import math
import struct
import sys
from fractions import Fraction

MAX_INPUT = 8 * 1024 * 1024
RATE = 16000
MAX_START = 120
MAX_TIME = 8
FORMATS = {".mp3":("mp3", {"mp3","mp3float"}),
           ".m4a":("mov", {"aac","alac"}),
           ".ogg":("ogg", {"vorbis","opus"}), ".opus":("ogg", {"opus"})}
_WIRE = struct.Struct("!dd")


def decode(data, suffix, clip_from, seconds):
    import av

    format, codecs = FORMATS[suffix]
    start = round(clip_from * RATE)
    wanted = min(round(seconds * RATE), MAX_TIME * RATE - 22)
    cap = start + wanted
    out = bytearray()

    def forbid_io(*args, **kwargs):
        raise OSError("external media input is disabled")

    options={"probesize":"262144","analyzeduration":"2000000","max_probe_packets":"64",
             "protocol_whitelist":"anx_memory_only","err_detect":"explode"}
    if format == "mov":
        options.update(enable_drefs="0",use_absolute_path="0")
    with av.open(io.BytesIO(data),mode="r",format=format,options=options,io_open=forbid_io) as container:
        streams = list(container.streams)
        if len(streams) != 1 or streams[0].type != "audio":
            raise ValueError("requires exactly one audio stream and no other streams")
        stream = streams[0]
        context = stream.codec_context
        if context.name not in codecs or not 8000 <= context.sample_rate <= 96000 or context.channels not in (1,2):
            raise ValueError("unsupported audio codec, sample rate or channel count")
        context.thread_count = 1
        resampler = av.AudioResampler(format="s16", layout="mono", rate=RATE)
        seen = 0

        def copy(frame):
            nonlocal seen
            for resampled in resampler.resample(frame):
                amount = resampled.samples
                lo, hi = max(0,start-seen), min(amount,cap-seen)
                if hi > lo:
                    out.extend(bytes(resampled.planes[0])[lo*2:hi*2])
                seen += amount
                if seen > cap:  # one extra sample proves a continuation exists
                    return True
            return False

        for index, packet in enumerate(container.demux(stream)):
            if index >= 20000 or packet.size > 1024*1024:
                raise ValueError("compressed audio packet budget exhausted")
            if packet.is_corrupt:
                raise ValueError("corrupt audio packet")
            for frame in packet.decode():
                if (frame.samples > 65536 or not 8000 <= frame.sample_rate <= 96000
                        or len(frame.layout.channels) not in (1,2) or frame.is_corrupt):
                    raise ValueError("invalid decoded frame")
                frame.pts = None  # constant output sample count, independent of container timestamps
                if copy(frame):
                    return bytes(out), True
        more = copy(None)
    if not out:
        raise ValueError("preview starts past end of audio, or no decodable audio")
    return bytes(out), more


def worker(argv=None):
    args = list(sys.argv[1:] if argv is None else argv)
    if args == ["--health"]:
        return health()
    if len(args)!=1 or args[0] not in FORMATS:
        return 2
    try:
        import av  # distinguish unavailable dependency from rejected input
    except (OSError,ImportError):
        return 3
    try:
        header = sys.stdin.buffer.read(_WIRE.size)
        start,seconds = _WIRE.unpack(header)
        if not (math.isfinite(start) and 0 <= start <= MAX_START and math.isfinite(seconds) and 1/RATE <= seconds <= MAX_TIME):
            return 2
        data = sys.stdin.buffer.read(MAX_INPUT+1)
        if not 0 < len(data) <= MAX_INPUT:
            return 2
        pcm, more = decode(data, args[0], start, seconds)
        if not 0 < len(pcm) <= MAX_TIME*RATE*2:
            return 2
        sys.stdout.buffer.write(bytes([int(more)])+pcm)
        return 0
    except (OSError,ValueError,RuntimeError,struct.error,av.FFmpegError):
        return 2


def health():
    try:
        import av
        ready = all(av.Codec(codec, "r").is_decoder for codec in ("aac","alac","mp3","opus","vorbis"))
        if not ready:
            return 3
        print("compressed-audio-ready")
        return 0
    except (ImportError,OSError,ValueError,RuntimeError):
        return 3


if __name__ == "__main__":
    sys.exit(worker())
