"""Source packaging and shared AU writer checks; no executable or DLL is loaded."""

import ast
import struct
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from agent_nexus import vnc
from agent_nexus.vnc_media_trace import MediaTrace
from scripts import freeze


def fake_pe(machine=0x8664, flags=0x2000, magic=0x20B):
    data = bytearray(128)
    data[:2] = b"MZ"
    struct.pack_into("<I4sH", data, 60, 64, b"PE\0\0", machine)
    struct.pack_into("<HH", data, 86, flags, magic)
    return data


class MediaPackagingTests(unittest.TestCase):
    def test_x64_preflight_distinguishes_missing_or_wrong_architecture(self):
        with tempfile.TemporaryDirectory() as temp, patch.object(freeze, "WINDOWS", True):
            dll = Path(temp) / freeze.NVENC_DLL
            with self.assertRaises(freeze.FreezeError):
                freeze.nvenc_freeze_input(dll)
            for contents in (b"MZ", fake_pe(machine=0x14C), fake_pe(flags=0), fake_pe(magic=0x10B)):
                dll.write_bytes(contents)
                with self.assertRaises(freeze.FreezeError):
                    freeze.nvenc_freeze_input(dll)
            dll.write_bytes(fake_pe())
            self.assertEqual(freeze.nvenc_freeze_input(dll), dll.resolve())
            with patch.object(freeze, "WINDOWS", False), self.assertRaises(freeze.FreezeError):
                freeze.nvenc_freeze_input(dll)

    def test_explicit_freeze_input_only_and_validation_before_output_removal(self):
        with tempfile.TemporaryDirectory() as temp, patch.object(freeze, "WINDOWS", True), \
                patch.object(freeze, "_pyinstaller") as external, patch.object(freeze, "remove") as remove:
            root = Path(temp)
            inherited = {freeze.NVENC_FREEZE_ENV: "not authorized"}
            freeze.freeze_core(root, "uv", root, "0.8.54", inherited)
            self.assertNotIn(freeze.NVENC_FREEZE_ENV, external.call_args.args[-1])
            dll = root / freeze.NVENC_DLL
            dll.write_bytes(fake_pe())
            freeze.freeze_core(root, "uv", root, "0.8.54", inherited, dxgi_nvenc_dll=dll)
            self.assertEqual(external.call_args.args[-1][freeze.NVENC_FREEZE_ENV], str(dll.resolve()))
            external.reset_mock()
            remove.reset_mock()
            dll.write_bytes(fake_pe(machine=0xAA64))
            with self.assertRaises(freeze.FreezeError):
                freeze.freeze_core(root, "uv", root, "0.8.54", inherited, dxgi_nvenc_dll=dll)
            remove.assert_not_called()
            external.assert_not_called()

    def test_spec_whitelists_exact_runtime_destination_only_on_windows(self):
        spec = ast.parse(freeze.SPEC.read_text(encoding="utf-8"))
        # Evaluate just the two harmless asset-list statements, not the real build.
        offset = next(i for i, node in enumerate(spec.body) if isinstance(node, ast.Assign)
                      and any(isinstance(target, ast.Name) and target.id == "binaries" for target in node.targets))
        plan = compile(ast.Module(body=spec.body[offset:offset + 2], type_ignores=[]), "<packaging-slice>", "exec")
        name = freeze.NVENC_FREEZE_ENV
        for windows, env, expected in (
            (True, {}, []), (False, {name: freeze.NVENC_DLL}, []),
            (True, {name: freeze.NVENC_DLL}, [(freeze.NVENC_DLL, "agent_nexus/native")]),
        ):
            with self.subTest(windows=windows, explicit=bool(env)):
                scope = {"WINDOWS": windows, "os": SimpleNamespace(environ=env),
                         "datas": [], "REPO": freeze.REPO}
                exec(plan, scope)
                self.assertEqual(scope["binaries"], expected)
                self.assertEqual(scope["datas"], [(
                    str(freeze.REPO / "agent_nexus" / "native" / "LICENSE-nvEncodeAPI.txt"),
                    "agent_nexus/native",
                )] if expected else [])


class CombinedWriterTests(unittest.IsolatedAsyncioTestCase):
    async def test_gpu_and_cpu_emit_identical_wire_but_only_cpu_owns_cpu_trace(self):
        for enabled in (False, True):
            with self.subTest(fence=enabled):
                writes = []
                for cpu in (False, True):
                    host = object.__new__(vnc.Session)
                    host._media_trace = trace = MediaTrace()
                    host.on_lane = host.continuous = False
                    host.writer = SimpleNamespace(write=Mock())
                    host.stats = SimpleNamespace(frame=Mock(), flow=Mock())
                    host._interval = lambda: 1 / 60
                    host.flow = vnc.Flow()
                    host.flow.enabled = enabled

                    async def drain():
                        pass

                    host._drain = drain
                    cpu_trace = {"trace": trace, "encode_id": trace.next_id()} if cpu else {}
                    data = b"\0\0\1\x65data"
                    cursor = bytes(17)
                    await host._write_h264_au(data, (64, 64), True, 1.0, cursor, **cpu_trace)
                    host.writer.write.assert_called_once()
                    saved = host.writer.write.call_args.args[0]
                    writes.append(saved)
                    self.assertEqual(struct.unpack_from(">II", saved, 16), (len(data), 1))
                    self.assertEqual(host.flow.seq, int(enabled))
                    if cpu:
                        events = trace.snapshot()
                        self.assertEqual(events[0].related, cpu_trace["encode_id"])
                        self.assertEqual([event.related for event in events if event.kind == "writer_enter"],
                                         [1 if enabled else -1])
                    else:
                        self.assertEqual(trace.snapshot(), ())
                self.assertEqual(*writes)
