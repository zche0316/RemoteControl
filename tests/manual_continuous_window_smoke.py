"""Continuous-control smoke using disposable windows; no clicks or typing."""
import json
import logging
from pathlib import Path
import subprocess
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from manual_shared_window_smoke import pump, wait_async
from AppKit import NSApplication, NSApplicationActivationPolicyAccessory, NSWorkspace, NSApplicationActivateIgnoringOtherApps
from ApplicationServices import (AXUIElementCreateApplication, AXUIElementPerformAction,
    AXUIElementSetAttributeValue, AXValueCreate, kAXValueCGPointType, kAXPositionAttribute,
    kAXMainAttribute, kAXRaiseAction, kAXMinimizedAttribute, kAXFocusedWindowAttribute)
from CoreFoundation import CFEqual
from agent.macos import mouse, shared_window as native


def verify_focus(presentation):
    focused = native.attribute(presentation.app, kAXFocusedWindowAttribute)
    front = NSWorkspace.sharedWorkspace().frontmostApplication()
    assert front is not None and front.processIdentifier() == presentation.pid
    assert focused is not None and CFEqual(focused, presentation.window)
    bounds = native.target_info(presentation.window_id)['kCGWindowBounds']
    assert mouse.window_hit_at(*mouse.window_relative_point(bounds, .5, .5)) == presentation.window_id


def main():
    logging.basicConfig(level=logging.INFO)
    app = NSApplication.sharedApplication()
    app.setActivationPolicy_(NSApplicationActivationPolicyAccessory)
    previous = NSWorkspace.sharedWorkspace().frontmostApplication()
    previous_ax = AXUIElementCreateApplication(previous.processIdentifier()) if previous else None
    previous_window = native.attribute(previous_ax, kAXFocusedWindowAttribute) if previous_ax else None
    fixture = Path(__file__).with_name('manual_shared_window_smoke.py')
    child = subprocess.Popen([sys.executable, str(fixture), '--fixture'], stdout=subprocess.PIPE, text=True)
    presentation = native.WindowPresentation(continuous=True)
    try:
        first, second = json.loads(child.stdout.readline())
        pump(.5)
        initial = wait_async(presentation.activate(first))
        front = NSWorkspace.sharedWorkspace().frontmostApplication()
        focused = native.attribute(presentation.app, kAXFocusedWindowAttribute)
        assert initial == 'ready', f'{initial}; frontPid={front.processIdentifier() if front else None}; targetPid={presentation.pid}; focusMatches={focused is not None and CFEqual(focused, presentation.window)}'
        verify_focus(presentation)
        _, other = native.bind_ax_window(native.target_info(second))
        assert other is not None
        bounds = native.target_info(first)['kCGWindowBounds']
        assert AXUIElementSetAttributeValue(other, kAXPositionAttribute,
            AXValueCreate(kAXValueCGPointType, (bounds['X'], bounds['Y']))) == 0
        for index in range(3):
            AXUIElementSetAttributeValue(other, kAXMainAttribute, True)
            AXUIElementPerformAction(other, kAXRaiseAction)
            pump(.25)
            assert presentation._refresh() == 'ready', 'covering window revoked authorization'
            focused = native.attribute(presentation.app, kAXFocusedWindowAttribute)
            assert focused is not None and not CFEqual(focused, presentation.window), 'fixture did not cover the target'
            assert all(not panel.isVisible() for panel in native.frame.panels)
            state = wait_async(presentation.focus_for_input())
            assert state == 'ready', f'restore failed: {state}; frontPid={NSWorkspace.sharedWorkspace().frontmostApplication().processIdentifier()}; targetPid={presentation.pid}; focusMatches={CFEqual(native.attribute(presentation.app, kAXFocusedWindowAttribute), presentation.window)}'
            verify_focus(presentation)
            print(f'PASS covered target restored for input without Resume ({index + 1}/3)', flush=True)
        assert AXUIElementSetAttributeValue(presentation.window, kAXMinimizedAttribute, True) == 0
        pump(.25)
        assert presentation._refresh() == 'ready', 'minimizing revoked authorization'
        assert wait_async(presentation.focus_for_input()) == 'ready'
        verify_focus(presentation)
        print('PASS minimized target restored for input without Resume', flush=True)
        assert wait_async(presentation.pause()) == 'paused_by_sharer'
        assert wait_async(presentation.focus_for_input()) == 'paused_by_sharer'
        initial = wait_async(presentation.activate(first))
        front = NSWorkspace.sharedWorkspace().frontmostApplication()
        focused = native.attribute(presentation.app, kAXFocusedWindowAttribute)
        assert initial == 'ready', f'{initial}; frontPid={front.processIdentifier() if front else None}; targetPid={presentation.pid}; focusMatches={focused is not None and CFEqual(focused, presentation.window)}'
        verify_focus(presentation)
        print('PASS manual pause requires explicit resume', flush=True)
        child.terminate()
        child.wait(timeout=5)
        pump(.25)
        assert presentation._refresh() == 'window_unavailable'
        print('PASS closing target never switches control to another window', flush=True)
    finally:
        wait_async(presentation.close())
        if child.poll() is None:
            child.terminate()
            child.wait(timeout=5)
        if previous:
            previous.activateWithOptions_(NSApplicationActivateIgnoringOtherApps)
            if previous_window:
                AXUIElementPerformAction(previous_window, kAXRaiseAction)
        pump(.2)


if __name__ == '__main__':
    main()
