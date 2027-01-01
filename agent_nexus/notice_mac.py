"""The notice's window on macOS (notice.py): a panel that never takes the focus, on every Space and over full screens.

The person at the Mac is told from the viewers by who sent an event: the hardware's have no process behind them, the
viewers' come from the remote desktop's (vnc_mac.Events). Listening needs the permission that sending does (辅助功能),
and without that one nobody can control this Mac either.
"""
from __future__ import annotations

import io
import math

import AppKit
import objc
import Quartz
from Foundation import NSData, NSMakeRect, NSObject, NSOperationQueue

from .notice import MARGIN, TICK_S, Pill

MOVES = (Quartz.kCGEventMouseMoved, Quartz.kCGEventLeftMouseDragged, Quartz.kCGEventRightMouseDragged,
         Quartz.kCGEventOtherMouseDragged)
#: both ways of asking for it, and macOS saying the tap was switched off because something took too long
PRESSES = (Quartz.kCGEventLeftMouseDown, Quartz.kCGEventRightMouseDown, Quartz.kCGEventOtherMouseDown,
           Quartz.kCGEventScrollWheel, Quartz.kCGEventKeyDown, Quartz.kCGEventFlagsChanged)
SWITCHED_OFF = (Quartz.kCGEventTapDisabledByTimeout, Quartz.kCGEventTapDisabledByUserInput)


class _View(AppKit.NSView):
    def initWithPill_(self, pill):
        self = objc.super(_View, self).initWithFrame_(NSMakeRect(0, 0, 10, 10))
        self.pill, self.picture = pill, None
        self.addTrackingArea_(AppKit.NSTrackingArea.alloc().initWithRect_options_owner_userInfo_(
            NSMakeRect(0, 0, 0, 0), AppKit.NSTrackingMouseEnteredAndExited | AppKit.NSTrackingMouseMoved
            | AppKit.NSTrackingActiveAlways | AppKit.NSTrackingInVisibleRect, self, None))
        return self

    def drawRect_(self, _rect):
        if self.picture is not None:
            self.picture.drawInRect_(self.bounds())

    def acceptsFirstMouse_(self, _event):
        return True

    @objc.python_method
    def x(self, event) -> float:
        return event.locationInWindow().x * self.window().backingScaleFactor()

    def mouseEntered_(self, event):
        self.pill.at(self.x(event))

    def mouseMoved_(self, event):
        self.pill.at(self.x(event))

    def mouseExited_(self, _event):
        self.pill.at(None)

    def mouseDown_(self, event):
        if not self.pill.on_button(self.x(event)):
            self.window().performWindowDragWithEvent_(event)

    def mouseUp_(self, event):
        self.pill.click(self.x(event))


class _Timer(NSObject):
    def initWithRun_(self, run):
        self = objc.super(_Timer, self).init()
        self.run = run
        return self

    def tick_(self, _timer):
        self.run()


class Window:
    def __init__(self, pill: Pill):
        self.pill = pill
        self.app = AppKit.NSApplication.sharedApplication()
        self.app.setActivationPolicy_(AppKit.NSApplicationActivationPolicyAccessory)
        if AppKit.NSScreen.mainScreen() is None:
            raise RuntimeError("no screen")
        panel = self.panel = AppKit.NSPanel.alloc().initWithContentRect_styleMask_backing_defer_(
            NSMakeRect(0, 0, 10, 10), AppKit.NSWindowStyleMaskBorderless | AppKit.NSWindowStyleMaskNonactivatingPanel,
            AppKit.NSBackingStoreBuffered, False)
        panel.setLevel_(AppKit.NSStatusWindowLevel)
        panel.setCollectionBehavior_(AppKit.NSWindowCollectionBehaviorCanJoinAllSpaces
                                     | AppKit.NSWindowCollectionBehaviorStationary
                                     | AppKit.NSWindowCollectionBehaviorFullScreenAuxiliary)
        panel.setOpaque_(False)
        panel.setBackgroundColor_(AppKit.NSColor.clearColor())
        panel.setHasShadow_(True)
        panel.setHidesOnDeactivate_(False)
        self.view = _View.alloc().initWithPill_(pill)
        panel.setContentView_(self.view)
        self.area = None
        self.tap = self._listen()

    def _listen(self):
        mask = sum(1 << kind for kind in MOVES + PRESSES)
        tap = Quartz.CGEventTapCreate(Quartz.kCGSessionEventTap, Quartz.kCGTailAppendEventTap,
                                      Quartz.kCGEventTapOptionListenOnly, mask, self._event, None)
        if tap is not None:
            source = Quartz.CFMachPortCreateRunLoopSource(None, tap, 0)
            Quartz.CFRunLoopAddSource(Quartz.CFRunLoopGetCurrent(), source, Quartz.kCFRunLoopCommonModes)
        return tap

    def _event(self, _proxy, kind, event, _info):
        if kind in SWITCHED_OFF:
            Quartz.CGEventTapEnable(self.tap, True)
        elif Quartz.CGEventGetIntegerValueField(event, Quartz.kCGEventSourceUnixProcessID) == 0:
            self.pill.used(math.hypot(Quartz.CGEventGetIntegerValueField(event, Quartz.kCGMouseEventDeltaX),
                                      Quartz.CGEventGetIntegerValueField(event, Quartz.kCGMouseEventDeltaY))
                           if kind in MOVES else None)
        return event

    def _tick(self) -> None:
        # the first one is the screen with the menu bar
        area = AppKit.NSScreen.screens()[0].visibleFrame()
        fresh = self.pill.tick()
        if not self.pill.visible:
            self.panel.orderOut_(None)
            return
        if not fresh and area == self.area:
            return
        scale = self.panel.backingScaleFactor()
        image, data = self.pill.image(scale), io.BytesIO()
        image.save(data, "PNG", compress_level=1)
        raw = data.getvalue()
        picture = AppKit.NSImage.alloc().initWithData_(NSData.dataWithBytes_length_(raw, len(raw)))
        width, height = image.width / scale, image.height / scale
        picture.setSize_((width, height))
        if area == self.area:  # where it is, or was dragged to: its right end stays
            old = self.panel.frame()
            right, bottom = old.origin.x + old.size.width, old.origin.y
        else:
            right, bottom = area.origin.x + area.size.width - MARGIN, area.origin.y + MARGIN
        self.area, self.view.picture = area, picture
        self.panel.setFrame_display_(NSMakeRect(right - width, bottom, width, height), True)
        self.view.setNeedsDisplay_(True)
        self.panel.invalidateShadow()
        self.panel.orderFrontRegardless()

    def run(self) -> None:
        timer = _Timer.alloc().initWithRun_(self._tick)
        AppKit.NSTimer.scheduledTimerWithTimeInterval_target_selector_userInfo_repeats_(TICK_S, timer, "tick:", None, True)
        self.app.run()

    def close(self) -> None:
        NSOperationQueue.mainQueue().addOperationWithBlock_(self._close)

    def _close(self) -> None:
        self.app.stop_(None)
        # stop_ takes effect after the next event
        self.app.postEvent_atStart_(AppKit.NSEvent.otherEventWithType_location_modifierFlags_timestamp_windowNumber_context_subtype_data1_data2_(
            AppKit.NSEventTypeApplicationDefined, (0, 0), 0, 0, 0, None, 0, 0, 0), True)
