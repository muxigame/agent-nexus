
import errno
import os
import sys

import pytest

from src import android_audio as audio


@pytest.mark.parametrize(("suffix", "code"), [(".mp3", 1), (".m4a", 2), (".ogg", 3), (".opus", 3)])
def test_bounds_include_only_expected_containers(suffix, code):
    assert audio._bounds(suffix, 120, 8) == (code, 120*audio.RATE, 8*audio.RATE)
    for bad in (("../mp3", 0, 1), (suffix, -0.01, 3), (suffix, 121, 1),
                (suffix, float("nan"), 1), (suffix, 0, float("inf")),
                (suffix, 0, 9), (suffix, False, 1), (suffix, 0, 0)):
        with pytest.raises(audio.AndroidAudioError):
            audio._bounds(*bad)


def test_reply_validates_protocol_and_bound():
    assert audio._parse(b"\x00\x01\x02",2) == (b"\x01\x02",False)
    assert audio._parse(b"\x01\x01\x02",1) == (b"\x01\x02",True)
    for data in (b"", b"\x02\x01\x02",b"\x00\x01",b"\x01\x01\x02",b"\x00" + b"\x00"*6):
        with pytest.raises(audio.AndroidAudioError):
            audio._parse(data,2)


@pytest.mark.skipif(os.name != "posix", reason="private POSIX fd/lock, no Android SDK needed")
def test_actual_worker_subprocess_only_receives_readonly_fd_and_output_is_bounded(tmp_path, monkeypatch):
    exe = tmp_path / "fixture-worker"
    exe.write_text("#!" + sys.executable + "\n" +
        "import errno,os,sys\n"
        "fd=int(sys.argv[1]); kind, offset, count=map(int,sys.argv[2:]); assert kind==1 and offset==0\n"
        "assert os.read(fd,100)==b'encoded-input' and 'fixture_private_env' not in os.environ\n"
        "try: os.write(fd,b'x')\n"
        "except OSError as exc: assert exc.errno==errno.EBADF\n"
        "else: raise AssertionError('writable descriptor inherited')\n"
        "os.write(1,b'\\x00'+b'\\x01\\x02'*(count+1 if count==2 else 1))\n",
        encoding="utf8")
    exe.chmod(0o700)
    monkeypatch.setattr(audio, "_paths", lambda: (exe, tmp_path))
    monkeypatch.setenv("fixture_private_env", "not forwarded")
    assert audio.decode_pcm(b"encoded-input", ".mp3", 0, 1/audio.RATE) == (b"\x01\x02", False)
    with pytest.raises(audio.AndroidAudioError, match="exceeded"):
        audio.decode_pcm(b"encoded-input", ".mp3", 0, 2/audio.RATE)
    import fcntl
    with (tmp_path/".anx-audio-preview.lock").open("r+b") as held:
        fcntl.flock(held, fcntl.LOCK_EX | fcntl.LOCK_NB)
        with pytest.raises(audio.AndroidAudioError, match="busy"):
            audio.decode_pcm(b"encoded-input", ".mp3", 0, 1/audio.RATE)

def test_android_preview_dispatch_uses_checked_bytes_and_keeps_wav_contract(tmp_path, monkeypatch):
    import io
    import wave
    from types import SimpleNamespace

    from src import audio_preview
    from src.policy import Policy
    from src.settings import Config

    root = tmp_path / "allowed"
    root.mkdir()
    checked = root / "fixture.mp3"
    outside = tmp_path / checked.name
    media = b"ID3" + b"x" * 100
    checked.write_bytes(media)
    outside.write_bytes(media)
    policy = Policy(Config(project_root=str(root), allowed_roots=[str(root)]))
    calls = []

    def decode(data, suffix, start, seconds):
        calls.append((data, suffix, start, seconds))
        return b"\x34\x12" * 16000, True

    monkeypatch.setattr(audio_preview, "sys", SimpleNamespace(platform="android"))
    monkeypatch.setattr(audio, "decode_pcm", decode)
    monkeypatch.setattr(audio_preview.subprocess, "run", lambda *a, **kw: pytest.fail("desktop worker was called"))
    data, meta = audio_preview.clip(policy, checked.name, str(root), 0.5, 1)
    with wave.open(io.BytesIO(data)) as wav:
        assert (wav.getnchannels(), wav.getsampwidth(), wav.getframerate(), wav.getnframes()) == (1, 2, 16000, 16000)
        assert wav.readframes(1) == b"\x34\x12"
    assert meta == {"status": "ok", "mime_type": "audio/wav", "start_seconds": 0.5,
                    "end_seconds": 1.5, "next_start_seconds": 1.5, "preview_limit_reached": False}
    assert audio_preview.view(policy, str(outside), None, 0, 1).is_error
    assert calls == [(media, ".mp3", 0.5, 1)]
