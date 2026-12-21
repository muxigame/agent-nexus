"""Tests for Win32 cursor binding lifetime, with every Win32 call mocked."""

import ctypes
import unittest
from concurrent.futures import ThreadPoolExecutor
from ctypes import wintypes
from threading import local
from unittest.mock import Mock, call, patch

from agent_nexus import vnc


class WindowsCursorBindingTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch.object(vnc, "_windows_cursor_local", local()))

    def test_configures_once_per_caller_thread(self):
        wrappers = [Mock() for _ in range(4)]
        with patch.object(ctypes, "WinDLL", side_effect=wrappers, create=True) as load:
            first = vnc._windows_cursor_bindings()
            self.assertIs(first, vnc._windows_cursor_bindings())
            with ThreadPoolExecutor(max_workers=1) as thread:
                other = thread.submit(vnc._windows_cursor_bindings).result()
                self.assertIs(other, thread.submit(vnc._windows_cursor_bindings).result())
            self.assertIsNot(first, other)
            self.assertIsNot(first[2], other[2])
            self.assertEqual(load.call_args_list, [call("user32"), call("gdi32")] * 2)
        for user32, gdi32 in (first[:2], other[:2]):
            self.assertEqual(user32.GetCursorInfo.argtypes, [ctypes.c_void_p])
            self.assertIs(user32.GetDC.restype, wintypes.HANDLE)
            self.assertIs(gdi32.SelectObject.restype, wintypes.HANDLE)

    def test_failed_configuration_is_retried(self):
        class BrokenUser32(Mock):
            @property
            def ReleaseDC(self):
                raise OSError("unavailable entry point")

        user32, gdi32 = Mock(), Mock()
        user32.GetCursorInfo.return_value = False
        with patch.object(ctypes, "WinDLL", create=True,
                          side_effect=[BrokenUser32(), Mock(), user32, gdi32]) as load:
            # The wrappers both load, but applying the signatures fails.
            with self.assertRaisesRegex(OSError, "unavailable entry point"):
                vnc._windows_cursor()
            self.assertFalse(hasattr(vnc._windows_cursor_local, "bindings"))
            self.assertIsNone(vnc._windows_cursor())
            self.assertIsNone(vnc._windows_cursor())
            self.assertEqual(load.call_args_list, [call("user32"), call("gdi32")] * 2)
            self.assertEqual(user32.GetCursorInfo.call_count, 2)

    def test_cursor_state_is_fresh_and_cleanup_order_is_unchanged(self):
        api, user32, gdi32 = Mock(), Mock(), Mock()
        for wrapper, names in (
            (user32, ("GetCursorInfo", "GetIconInfo", "GetDC", "DrawIconEx", "ReleaseDC")),
            (gdi32, ("GetObjectW", "DeleteObject", "CreateCompatibleDC",
                     "CreateDIBSection", "SelectObject", "DeleteDC")),
        ):
            for name in names:
                api.attach_mock(getattr(wrapper, name), name)

        cursor = 101
        query_instances = []
        buffer = ctypes.create_string_buffer(8)
        user32.GetDC.return_value = 401
        gdi32.CreateCompatibleDC.return_value = 402
        gdi32.SelectObject.return_value = 404

        def get_cursor_info(pointer):
            info = pointer._obj
            query_instances.append(info)
            info.flags, info.hCursor = 1, cursor
            return True

        def get_icon_info(handle, pointer):
            pointer._obj.hbmMask, pointer._obj.hbmColor = handle + 100, handle + 150
            pointer._obj.xHotspot = 1
            return True

        def get_object(_bitmap, _size, pointer):
            pointer._obj.bmWidth, pointer._obj.bmHeight = 2, 1

        def make_dib(_dc, _header, _mode, pointer, _section, _offset):
            pointer._obj.value = ctypes.addressof(buffer)
            return 403

        user32.GetCursorInfo.side_effect = get_cursor_info
        user32.GetIconInfo.side_effect = get_icon_info
        gdi32.GetObjectW.side_effect = get_object
        gdi32.CreateDIBSection.side_effect = make_dib

        with patch.object(ctypes, "WinDLL", side_effect=[user32, gdi32], create=True) as load:
            self.assertEqual(vnc._windows_cursor(known=101), (101, None, None))
            self.assertEqual([step[0] for step in api.mock_calls], ["GetCursorInfo"])
            api.reset_mock()
            key, hotspot, image = vnc._windows_cursor(known=99)
            self.assertEqual((key, hotspot, image.size), (101, (1, 0), (2, 1)))
            self.assertEqual(image.tobytes(), bytes(8))
            self.assertEqual([step[0] for step in api.mock_calls], [
                "GetCursorInfo", "GetIconInfo", "GetObjectW", "DeleteObject", "DeleteObject",
                "GetDC", "CreateCompatibleDC", "CreateDIBSection", "SelectObject", "DrawIconEx",
                "DrawIconEx", "SelectObject", "DeleteObject", "DeleteDC", "ReleaseDC",
            ])
            self.assertEqual(api.mock_calls[-4:], [
                call.SelectObject(402, 404), call.DeleteObject(403), call.DeleteDC(402), call.ReleaseDC(None, 401),
            ])
            self.assertEqual(gdi32.DeleteObject.call_args_list, [call(201), call(251), call(403)])

            api.reset_mock()
            cursor = 102
            user32.DrawIconEx.side_effect = OSError("simulated draw failure")
            with self.assertRaisesRegex(OSError, "simulated draw failure"):
                vnc._windows_cursor(known=key)
            user32.GetIconInfo.assert_called_once()
            self.assertEqual(user32.GetIconInfo.call_args.args[0], 102)
            self.assertEqual(gdi32.DeleteObject.call_args_list, [call(202), call(252), call(403)])
            self.assertEqual(api.mock_calls[-4:], [
                call.SelectObject(402, 404), call.DeleteObject(403), call.DeleteDC(402), call.ReleaseDC(None, 401),
            ])
            self.assertEqual(load.call_args_list, [call("user32"), call("gdi32")])
            self.assertEqual(len({id(info) for info in query_instances}), 3)
