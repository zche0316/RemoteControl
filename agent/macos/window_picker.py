"""Local confirmation of the control target; never captures window pixels."""
from __future__ import annotations

import asyncio
import os
import logging

from AppKit import (
    NSApplication, NSBackingStoreBuffered, NSBezierPath, NSButton, NSColor,
    NSEvent, NSFont, NSPanel, NSScreen, NSStatusWindowLevel, NSTextField,
    NSView, NSWindow, NSWindowCollectionBehaviorCanJoinAllSpaces,
    NSWindowCollectionBehaviorFullScreenAuxiliary, NSWindowSharingNone,
    NSWindowStyleMaskBorderless, NSWindowStyleMaskClosable, NSWindowStyleMaskTitled,
)
from Foundation import NSObject, NSTimer
from agent.macos import mouse
from agent.macos.shared_window import on_main

logger = logging.getLogger(__name__)
_active_picker = None


def selectable_windows():
    return [w for w in mouse.list_windows(include_hidden=True)
            if w.get('owner_pid') != os.getpid()]


def window_at_point(point, overlay_ids, blocked_ids=()):
    """Resolve the real hit below our overlays, never a window behind a popup."""
    below = 0
    for _ in range(len(overlay_ids) + 1):
        hit = int(NSWindow.windowNumberAtPoint_belowWindowWithWindowNumber_(point, below))
        if not hit or hit in blocked_ids:
            return None
        if hit not in overlay_ids:
            return next((w for w in mouse.list_windows() if w['id'] == hit
                         and w.get('owner_pid') != os.getpid()), None)
        if hit == below:
            return None
        below = hit
    return None


def local_window_rect(bounds, screen_origin, primary_height):
    return ((bounds['x'] - screen_origin[0],
             primary_height - bounds['y'] - bounds['height'] - screen_origin[1]),
            (bounds['width'], bounds['height']))


class PickerPanel(NSPanel):
    def canBecomeKeyWindow(self):
        return True

    def canBecomeMainWindow(self):
        return False


class PickerCanvas(NSView):
    def drawRect_(self, _rect):
        NSColor.colorWithCalibratedWhite_alpha_(0, .06).setFill()
        NSBezierPath.fillRect_(self.bounds())
        picker = getattr(self, 'picker', None)
        candidate = picker.candidate if picker is not None else None
        if candidate is not None:
            rect = local_window_rect(candidate, self.window().frame().origin,
                                     mouse.main_display_bounds()['height'])
            NSColor.colorWithCalibratedRed_green_blue_alpha_(.12, .85, .35, 1).setStroke()
            path = NSBezierPath.bezierPathWithRoundedRect_xRadius_yRadius_(rect, 7, 7)
            path.setLineWidth_(5)
            path.stroke()

    def acceptsFirstMouse_(self, _event):
        return True

    def mouseDown_(self, event):
        point = self.window().convertPointToScreen_(event.locationInWindow())
        self.picker.selectAtPoint_(point)

    def rightMouseDown_(self, _event):
        self.picker.cancel_(None)

    def keyDown_(self, event):
        if event.keyCode() == 53:
            self.picker.cancel_(None)
        # Other shortcuts (including Space navigation) are handled by macOS.

    def acceptsFirstResponder(self):
        return True


class WindowPicker(NSObject):
    def showWithWindows_result_(self, _windows, result):
        self.result = result
        self.candidate = None
        self.selected = None
        self.finished = False
        self.overlays = []
        self.canvases = []
        for screen in NSScreen.screens():
            panel = PickerPanel.alloc().initWithContentRect_styleMask_backing_defer_(
                screen.frame(), NSWindowStyleMaskBorderless, NSBackingStoreBuffered, False)
            self.configurePanel_(panel)
            panel.setLevel_(NSStatusWindowLevel + 1)
            panel.setOpaque_(False)
            panel.setBackgroundColor_(NSColor.clearColor())
            panel.setHasShadow_(False)
            canvas = PickerCanvas.alloc().initWithFrame_(((0, 0), screen.frame().size))
            canvas.picker = self
            panel.setContentView_(canvas)
            panel.orderFrontRegardless()
            self.overlays.append(panel)
            self.canvases.append(canvas)

        self.panel = PickerPanel.alloc().initWithContentRect_styleMask_backing_defer_(
            ((0, 0), (620, 190)), NSWindowStyleMaskTitled | NSWindowStyleMaskClosable,
            NSBackingStoreBuffered, False)
        self.configurePanel_(self.panel)
        self.panel.setTitle_('Choose the shared window')
        self.panel.setLevel_(NSStatusWindowLevel + 2)
        self.panel.setDelegate_(self)
        root = self.panel.contentView()
        message = NSTextField.wrappingLabelWithString_(
            'Point to the window you are sharing, then click it. '
            'You can switch desktops first. Press Esc to cancel.')
        message.setFrame_(((20, 126), (580, 44)))
        root.addSubview_(message)
        self.caption = NSTextField.wrappingLabelWithString_('Move the pointer over a window…')
        self.caption.setFont_(NSFont.boldSystemFontOfSize_(15))
        self.caption.setFrame_(((20, 68), (580, 50)))
        root.addSubview_(self.caption)
        self.allow = self.addButton_title_action_frame_(root, 'Allow control', 'confirm:', ((432, 18), (168, 36)))
        self.allow.setEnabled_(False)
        self.allow.setKeyEquivalent_('\r')
        self.another = self.addButton_title_action_frame_(root, 'Choose another', 'chooseAgain:', ((230, 18), (190, 36)))
        self.another.setEnabled_(False)
        cancel = self.addButton_title_action_frame_(root, 'Cancel', 'cancel:', ((110, 18), (108, 36)))
        cancel.setKeyEquivalent_('\x1b')
        visible = NSScreen.mainScreen().visibleFrame()
        self.panel.setFrameOrigin_((visible.origin.x + max(10, (visible.size.width - 620) / 2),
                                    visible.origin.y + visible.size.height - 230))
        NSApplication.sharedApplication().activateIgnoringOtherApps_(True)
        self.panel.makeKeyAndOrderFront_(None)
        self.timer = NSTimer.scheduledTimerWithTimeInterval_target_selector_userInfo_repeats_(
            .05, self, 'updateHover:', None, True)
        return self

    def configurePanel_(self, panel):
        panel.setReleasedWhenClosed_(False)
        panel.setHidesOnDeactivate_(False)
        panel.setSharingType_(NSWindowSharingNone)
        panel.setCollectionBehavior_(NSWindowCollectionBehaviorCanJoinAllSpaces |
                                     NSWindowCollectionBehaviorFullScreenAuxiliary)

    def addButton_title_action_frame_(self, root, title, action, frame):
        button = NSButton.alloc().initWithFrame_(frame)
        button.setTitle_(title)
        button.setTarget_(self)
        button.setAction_(action)
        root.addSubview_(button)
        return button

    def candidateAtPoint_(self, point):
        return window_at_point(point, {int(p.windowNumber()) for p in self.overlays},
                               {int(self.panel.windowNumber())})

    def updateHover_(self, _timer):
        if self.finished or self.selected is not None:
            return
        self.candidate = self.candidateAtPoint_(NSEvent.mouseLocation())
        if self.candidate:
            self.caption.setStringValue_(self.candidate['owner'] + ' — ' +
                                         (self.candidate.get('name') or 'Untitled window'))
        else:
            self.caption.setStringValue_('Move the pointer over a window…')
        for canvas in self.canvases:
            canvas.setNeedsDisplay_(True)

    def selectAtPoint_(self, point):
        if self.finished or self.selected is not None:
            return
        self.candidate = self.candidateAtPoint_(point)
        logger.info("desktop picker click point=%s window=%s", point,
                    self.candidate['id'] if self.candidate else None)
        if self.candidate is None:
            return
        self.selected = dict(self.candidate)
        self.caption.setStringValue_(self.selected['owner'] + ' — ' +
                                     (self.selected.get('name') or 'Untitled window'))
        self.allow.setEnabled_(True)
        self.another.setEnabled_(True)
        for canvas in self.canvases:
            canvas.setNeedsDisplay_(True)
        self.panel.makeKeyAndOrderFront_(None)

    def chooseAgain_(self, _sender):
        self.selected = self.candidate = None
        self.allow.setEnabled_(False)
        self.another.setEnabled_(False)
        self.updateHover_(None)

    def confirm_(self, _sender):
        if not self.finished and self.selected is not None:
            # Recheck existence; an already closed selection cannot authorize ID reuse.
            current = next((w for w in selectable_windows() if w['id'] == self.selected['id']
                            and w.get('owner_pid') == self.selected.get('owner_pid')), None)
            if current is None:
                self.chooseAgain_(None)
                return
            self.finished = True
            self.result(self.selected['id'])

    def cancel_(self, _sender):
        if not self.finished:
            self.finished = True
            self.result(None)

    def windowWillClose_(self, _notification):
        self.cancel_(None)

    def cleanup(self):
        self.finished = True
        if getattr(self, 'timer', None) is not None:
            self.timer.invalidate()
            self.timer = None
        for canvas in self.canvases:
            canvas.picker = None
        for panel in self.overlays:
            panel.orderOut_(None)
            panel.close()
        self.canvases = []
        self.overlays = []


async def select_window(websocket):
    """Wait without blocking Cocoa or the websocket loop; close on disconnect."""
    global _active_picker
    loop = asyncio.get_running_loop()
    result = loop.create_future()
    picker = None
    closed = None

    def finish(value):
        def resolve():
            if not result.done():
                result.set_result(value)
        loop.call_soon_threadsafe(resolve)

    def show():
        global _active_picker
        if _active_picker is not None:
            return None
        windows = selectable_windows()
        if not windows:
            return None
        picker = WindowPicker.alloc().init()
        try:
            _active_picker = picker.showWithWindows_result_(windows, finish)
            return _active_picker
        except Exception:
            picker.cleanup()
            panel = getattr(picker, 'panel', None)
            if panel is not None:
                panel.setDelegate_(None)
                panel.close()
            _active_picker = None
            raise

    try:
        picker = await on_main(show)
        if picker is None:
            return None
        closed = asyncio.create_task(websocket.wait_closed())
        done, _ = await asyncio.wait((result, closed), timeout=120,
                                     return_when=asyncio.FIRST_COMPLETED)
        return result.result() if result in done else None
    finally:
        result.cancel()
        if closed is not None:
            closed.cancel()
            await asyncio.gather(closed, return_exceptions=True)
        if picker is not None:
            def dismiss():
                global _active_picker
                picker.cleanup()
                picker.panel.orderOut_(None)
                picker.panel.setDelegate_(None)
                picker.panel.close()
                if _active_picker is picker:
                    _active_picker = None
            await on_main(dismiss)
