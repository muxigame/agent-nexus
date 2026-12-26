"""On-demand remote virtual display manager (macOS CGVirtualDisplay, Linux xrandr, Windows VDD).

Used by :mod:`agent_nexus.vnc` when the viewer clicks ``+`` on the remote desktop's monitor tab strip
(``{"t": "screen-add", "width": 1920, "height": 1080}``).

- **macOS (darwin)**: Uses Apple's built-in ``CGVirtualDisplay`` (CoreGraphics via pyobjc, macOS 11+,
  zero third-party drivers). Holding the returned object keeps the virtual monitor alive; releasing it
  cleanly removes the display on session close.
- **Linux (X11)**: Uses ``xrandr`` to enable a disconnected ``VIRTUAL*`` output (or ``--setmonitor``
  virtual output when available) and cleans it up on close.
- **Windows (win32)**: Looks for an installed Indirect Display Driver (Virtual Display Driver /
  IddSampleDriver / Parsec VDD); if none is installed, returns a clear Chinese error explaining why
  Windows requires a UMDF IDD driver.
"""
from __future__ import annotations

import contextlib
import logging
import os
import shutil
import subprocess
import sys
import threading

log = logging.getLogger(__name__)


class VirtualDisplayError(Exception):
    """Short Chinese reason shown as a toast in the remote desktop viewer."""


class VirtualDisplayManager:
    """Tracks virtual displays created by one remote desktop session and cleans them up on close."""

    def __init__(self, platform: str | None = None):
        self.platform = platform or sys.platform
        self._lock = threading.Lock()
        self._handles: list = []

    def create(self, width: int = 1920, height: int = 1080, refresh: int = 60) -> str:
        width = max(800, min(3840, int(width or 1920)))
        height = max(600, min(2160, int(height or 1080)))
        refresh = max(30, min(120, int(refresh or 60)))
        if self.platform == "darwin":
            return self._create_mac(width, height, refresh)
        if self.platform.startswith("linux"):
            return self._create_linux(width, height, refresh)
        if self.platform == "win32":
            return self._create_windows(width, height, refresh)
        raise VirtualDisplayError("当前系统不支持创建远程虚拟屏")

    def _create_mac(self, width: int, height: int, refresh: int) -> str:
        try:
            import objc
            # CoreGraphics private/public CGVirtualDisplay classes available on macOS 11+
            objc.loadBundle("CoreGraphics", globals(),
                            bundle_path="/System/Library/Frameworks/CoreGraphics.framework")
            Descriptor = objc.lookUpClass("CGVirtualDisplayDescriptor")
            Settings = objc.lookUpClass("CGVirtualDisplaySettings")
            Mode = objc.lookUpClass("CGVirtualDisplayMode")
            Display = objc.lookUpClass("CGVirtualDisplay")
        except Exception as exc:
            raise VirtualDisplayError(f"macOS 虚拟屏框架不可用（{type(exc).__name__}）") from None

        with self._lock:
            seq = len(self._handles) + 1
            desc = Descriptor.alloc().init()
            desc.setName_(f"Agent Nexus Virtual {seq}")
            desc.setMaxPixelsWide_(width)
            desc.setMaxPixelsHigh_(height)
            desc.setSizeInMillimeters_((527, 296))
            desc.setProductID_(0x1234 + seq)
            desc.setVendorID_(0x5678)
            desc.setSerialNum_(0x0001 + seq)
            display = Display.alloc().initWithDescriptor_(desc)
            if display is None:
                raise VirtualDisplayError("macOS 创建虚拟屏失败（CGVirtualDisplay 返回空）")
            mode = Mode.alloc().initWithWidth_height_refreshRate_(width, height, float(refresh))
            settings = Settings.alloc().init()
            settings.setHiDPI_(0)
            settings.setModes_([mode])
            if not display.applySettings_(settings):
                raise VirtualDisplayError("macOS 应用虚拟屏分辨率失败")
            self._handles.append(("mac", display))
            log.info("virtual display: created macOS CGVirtualDisplay #%d (%dx%d@%d)", seq, width, height, refresh)
            return f"Agent Nexus Virtual {seq}"

    def _create_linux(self, width: int, height: int, refresh: int) -> str:
        if not os.environ.get("DISPLAY") or not shutil.which("xrandr"):
            raise VirtualDisplayError("Linux 创建虚拟屏需要 X11 环境与 xrandr")
        probe = subprocess.run(["xrandr", "--query"], stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                               text=True, timeout=5, check=False)
        if probe.returncode != 0:
            raise VirtualDisplayError("xrandr 查询失败")
        disconnected = [line.split()[0] for line in probe.stdout.splitlines()
                        if " disconnected" in line and line.split()[0].upper().startswith(("VIRTUAL", "HDMI", "DP", "DUMMY"))]
        if not disconnected:
            raise VirtualDisplayError("未找到可用的空闲虚拟输出（需 xserver-xorg-video-dummy 或 VIRTUAL 输出）")
        output = disconnected[0]
        mode_name = f"anx_{width}x{height}"
        cvt = subprocess.run(["cvt", str(width), str(height), str(refresh)],
                             stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, timeout=5, check=False)
        modeline = next((line.split("Modeline", 1)[1].strip() for line in cvt.stdout.splitlines()
                         if "Modeline" in line), None)
        if modeline:
            parts = modeline.split()
            subprocess.run(["xrandr", "--newmode", mode_name, *parts[1:]],
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=5, check=False)
            subprocess.run(["xrandr", "--addmode", output, mode_name],
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=5, check=False)
        active = next((line.split()[0] for line in probe.stdout.splitlines() if " connected" in line), None)
        cmd = ["xrandr", "--output", output, "--mode", mode_name]
        if active:
            cmd += ["--right-of", active]
        res = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, timeout=5, check=False)
        if res.returncode != 0:
            raise VirtualDisplayError(f"启用虚拟输出 {output} 失败：{res.stderr.strip()[:80] or '未知错误'}")
        with self._lock:
            self._handles.append(("linux", output))
        log.info("virtual display: enabled X11 output %s (%dx%d)", output, width, height)
        return output

    def _create_windows(self, width: int, height: int, refresh: int) -> str:
        # Windows requires a signed UMDF Indirect Display Driver (e.g. Virtual Display Driver / IddSampleDriver).
        # Support standard VDD CLI / Pipe if installed; otherwise report a clear actionable message.
        for cli in ("vdd-cli.exe", "VirtualDisplayDriver.exe", "IddController.exe"):
            exe = shutil.which(cli)
            if exe:
                res = subprocess.run([exe, "add", f"{width}x{height}@{refresh}"],
                                     stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, timeout=8, check=False)
                if res.returncode == 0:
                    with self._lock:
                        self._handles.append(("win", exe))
                    return f"VDD {width}x{height}"
        raise VirtualDisplayError("当前 Windows 未安装虚拟显示器驱动（需安装 Virtual Display Driver / IddSampleDriver）")

    def close_all(self) -> None:
        with self._lock:
            handles, self._handles = self._handles, []
        for kind, handle in handles:
            with contextlib.suppress(Exception):
                if kind == "linux":
                    subprocess.run(["xrandr", "--output", handle, "--off"],
                                   stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=5, check=False)
                elif kind == "win":
                    subprocess.run([handle, "remove"],
                                   stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=5, check=False)
                # macOS: dropping the CGVirtualDisplay reference destroys the virtual display cleanly.
