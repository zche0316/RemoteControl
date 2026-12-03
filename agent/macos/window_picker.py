"""Local confirmation of the control target; never captures window pixels."""
from __future__ import annotations

import asyncio
import os

from AppKit import (
    NSApplication, NSBackingStoreBuffered, NSButton, NSFloatingWindowLevel,
    NSPanel, NSPopUpButton, NSTextField, NSWindowCollectionBehaviorCanJoinAllSpaces,
    NSWindowStyleMaskClosable, NSWindowStyleMaskTitled,
)
from Foundation import NSObject
from agent.macos import mouse
from agent.macos.shared_window import on_main

_active_picker = None


def selectable_windows():
    return [w for w in mouse.list_windows(include_hidden=True)
            if w.get('owner_pid') != os.getpid() and w.get('name')]


class WindowPicker(NSObject):
    def showWithWindows_result_(self, windows, result):
        self.windows = windows
        self.result = result
        self.panel = NSPanel.alloc().initWithContentRect_styleMask_backing_defer_(
            ((0, 0), (620, 220)), NSWindowStyleMaskTitled | NSWindowStyleMaskClosable,
            NSBackingStoreBuffered, False)
        self.panel.setTitle_('Allow remote control')
        self.panel.setReleasedWhenClosed_(False)
        self.panel.setHidesOnDeactivate_(False)
        self.panel.setLevel_(NSFloatingWindowLevel)
        self.panel.setCollectionBehavior_(NSWindowCollectionBehaviorCanJoinAllSpaces)
        self.panel.setDelegate_(self)
        root = self.panel.contentView()
        message = NSTextField.wrappingLabelWithString_(
            'Select the same window you are sharing in Squidly. '
            'The other person will be able to click and type in this window.')
        message.setFrame_(((24, 143), (572, 52)))
        root.addSubview_(message)
        self.popup = NSPopUpButton.alloc().initWithFrame_pullsDown_(((24, 92), (572, 32)), False)
        self.popup.addItemWithTitle_('Choose a window…')
        for w in windows:
            self.popup.addItemWithTitle_(f"{w['owner']} — {w['name']} [{w['id']}]")
        self.popup.setTarget_(self)
        self.popup.setAction_('selectionChanged:')
        root.addSubview_(self.popup)
        self.allow = NSButton.alloc().initWithFrame_(((412, 22), (184, 36)))
        self.allow.setTitle_('Allow control')
        self.allow.setTarget_(self)
        self.allow.setAction_('confirm:')
        self.allow.setEnabled_(False)
        root.addSubview_(self.allow)
        cancel = NSButton.alloc().initWithFrame_(((292, 22), (108, 36)))
        cancel.setTitle_('Cancel')
        cancel.setTarget_(self)
        cancel.setAction_('cancel:')
        root.addSubview_(cancel)
        self.panel.center()
        NSApplication.sharedApplication().activateIgnoringOtherApps_(True)
        self.panel.makeKeyAndOrderFront_(None)
        return self

    def selectionChanged_(self, _sender):
        self.allow.setEnabled_(self.popup.indexOfSelectedItem() > 0)

    def confirm_(self, _sender):
        index = self.popup.indexOfSelectedItem() - 1
        if 0 <= index < len(self.windows):
            self.result(self.windows[index]['id'])

    def cancel_(self, _sender):
        self.result(None)

    def windowWillClose_(self, _notification):
        self.result(None)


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
        _active_picker = WindowPicker.alloc().init().showWithWindows_result_(windows, finish)
        return _active_picker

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
                picker.panel.orderOut_(None)
                picker.panel.setDelegate_(None)
                picker.panel.close()
                if _active_picker is picker:
                    _active_picker = None
            await on_main(dismiss)
