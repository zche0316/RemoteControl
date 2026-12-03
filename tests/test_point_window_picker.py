import os
import unittest
from unittest.mock import AsyncMock, Mock, patch
from agent.macos import window_picker as picker
from agent.macos import shared_window as native


class HitTests(unittest.TestCase):
    def test_overlay_is_skipped_but_real_popup_never_selects_window_behind_it(self):
        windows = [{'id': 42, 'owner_pid': 100, 'owner': 'Test', 'name': 'Document'}]
        with (patch.object(picker, 'NSWindow') as window,
              patch.object(picker.mouse, 'list_windows', return_value=windows)):
            window.windowNumberAtPoint_belowWindowWithWindowNumber_.side_effect = [900, 42]
            self.assertEqual(picker.window_at_point((10, 20), {900})['id'], 42)
            window.windowNumberAtPoint_belowWindowWithWindowNumber_.side_effect = [900, 99]
            self.assertIsNone(picker.window_at_point((10, 20), {900}))

    def test_overlay_accepts_the_first_click_and_routes_it_to_selection_only(self):
        picker.NSApplication.sharedApplication()
        panel = picker.PickerPanel.alloc().initWithContentRect_styleMask_backing_defer_(
            ((20, 30), (100, 100)), picker.NSWindowStyleMaskBorderless,
            picker.NSBackingStoreBuffered, False)
        panel.setReleasedWhenClosed_(False)
        canvas = picker.PickerCanvas.alloc().initWithFrame_(((0, 0), (100, 100)))
        panel.setContentView_(canvas)
        canvas.picker = Mock()
        event = Mock()
        event.locationInWindow.return_value = (10, 20)
        expected = panel.convertPointToScreen_((10, 20))
        try:
            canvas.mouseDown_(event)
            self.assertTrue(canvas.acceptsFirstMouse_(event))
            canvas.picker.selectAtPoint_.assert_called_once_with(expected)
        finally:
            canvas.picker = None
            panel.close()

    def test_confirmation_panel_is_not_a_selectable_target(self):
        with patch.object(picker, 'NSWindow') as window:
            window.windowNumberAtPoint_belowWindowWithWindowNumber_.return_value = 901
            self.assertIsNone(picker.window_at_point((10, 20), {900}, {901}))

    def test_desktop_and_agent_windows_cannot_be_selected(self):
        with (patch.object(picker, 'NSWindow') as window,
              patch.object(picker.mouse, 'list_windows', return_value=[{'id':42,'owner_pid':os.getpid()}])):
            window.windowNumberAtPoint_belowWindowWithWindowNumber_.return_value = 0
            self.assertIsNone(picker.window_at_point((10, 20), set()))
            window.windowNumberAtPoint_belowWindowWithWindowNumber_.return_value = 42
            self.assertIsNone(picker.window_at_point((10, 20), set()))

    def test_preview_coordinates_support_left_and_upper_displays(self):
        bounds = dict(x=-1800, y=-200, width=700, height=500)
        self.assertEqual(picker.local_window_rect(bounds, (-1920, 0), 956), ((120, 656), (700, 500)))
        self.assertEqual(picker.local_window_rect(bounds, (-1920, 400), 956), ((120, 256), (700, 500)))


class ConfirmationTests(unittest.TestCase):
    def controller(self):
        controller = picker.WindowPicker.alloc().init()
        controller.finished = False
        controller.selected = controller.candidate = None
        controller.caption = Mock()
        controller.allow = Mock()
        controller.another = Mock()
        controller.canvases = []
        controller.panel = Mock()
        controller.result = Mock()
        return controller

    def test_click_selects_and_requires_explicit_allow_control(self):
        controller = self.controller()
        target = dict(id=42, owner_pid=100, owner='Test', name='Document')
        with patch.object(picker.WindowPicker, 'candidateAtPoint_', return_value=target):
            controller.selectAtPoint_((10, 20))
        self.assertEqual(controller.selected['id'], 42)
        controller.result.assert_not_called()
        with patch.object(picker, 'selectable_windows', return_value=[target]):
            controller.confirm_(None)
        controller.result.assert_called_once_with(42)

    def test_closed_or_reused_selected_window_is_not_confirmed(self):
        controller = self.controller()
        controller.selected = dict(id=42, owner_pid=100)
        with (patch.object(picker, 'selectable_windows', return_value=[dict(id=42, owner_pid=999)]),
              patch.object(picker.WindowPicker, 'updateHover_')):
            controller.confirm_(None)
        controller.result.assert_not_called()
        self.assertIsNone(controller.selected)

    def test_cancel_is_idempotent_and_never_returns_a_target(self):
        controller = self.controller()
        controller.cancel_(None)
        controller.cancel_(None)
        controller.result.assert_called_once_with(None)


class SpaceBindingTests(unittest.IsolatedAsyncioTestCase):
    async def test_application_is_activated_before_retrying_unavailable_ax_windows(self):
        presentation = native.WindowPresentation(continuous=True)
        with (patch.object(presentation, '_activate', side_effect=['window_binding_unavailable','ready']) as activate,
              patch.object(presentation, '_prepare_binding', return_value='ready') as prepare,
              patch.object(presentation, '_refresh', return_value='ready'),
              patch.object(native.asyncio, 'sleep', AsyncMock()),
              patch.object(presentation, 'pause', AsyncMock()) as pause):
            self.assertEqual(await presentation.activate(42), 'ready')
        prepare.assert_called_once_with(42)
        self.assertEqual([call.args for call in activate.call_args_list], [(42,), (42,)])
        pause.assert_not_awaited()

    async def test_permanently_missing_ax_windows_fail_after_bounded_retries(self):
        presentation = native.WindowPresentation(continuous=True)
        with (patch.object(presentation, '_activate', return_value='window_binding_unavailable') as activate,
              patch.object(presentation, '_prepare_binding', return_value='ready'),
              patch.object(native.asyncio, 'sleep', AsyncMock()),
              patch.object(presentation, 'pause', AsyncMock()) as pause):
            self.assertEqual(await presentation.activate(42), 'window_binding_unavailable')
        self.assertEqual(activate.call_count, 9)
        pause.assert_awaited_once_with('window_binding_unavailable')
