import json
import unittest
from contextlib import ExitStack
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

from agent import server
from agent.macos import shared_window as native


def info(pid=100):
    return {'kCGWindowNumber': 42, 'kCGWindowOwnerPID': pid,
            'kCGWindowBounds': {'X': 10, 'Y': 20, 'Width': 400, 'Height': 300}}


class ContinuousPresentationTests(unittest.IsolatedAsyncioTestCase):
    def presentation(self, visible=True, foreground=False, minimized=False):
        presentation = native.WindowPresentation(continuous=True)
        presentation.window_id, presentation.pid = 42, 100
        presentation.app, presentation.window = Mock(), Mock()
        presentation.paused_reason = None
        stack = ExitStack()
        self.addCleanup(stack.close)
        frame = stack.enter_context(patch.object(native, 'frame'))
        frame.owner = presentation
        stack.enter_context(patch.object(native, 'target_info', side_effect=lambda _id, include_hidden=False:
                                        info() if include_hidden or visible else None))
        stack.enter_context(patch.object(native, 'AXIsProcessTrusted', return_value=True))
        stack.enter_context(patch.object(native, 'NSWorkspace')).sharedWorkspace.return_value.frontmostApplication.return_value = Mock(
            processIdentifier=Mock(return_value=100 if foreground else 200))
        stack.enter_context(patch.object(native, 'attribute', side_effect=lambda obj, name:
                                        minimized if name == native.kAXMinimizedAttribute else presentation.window))
        stack.enter_context(patch.object(native, 'CFEqual', return_value=True))
        stack.enter_context(patch.object(native, 'NSTimer'))
        stack.enter_context(patch.object(native.mouse, 'window_hit_at', return_value=42))
        return presentation, frame

    async def test_restore_retries_application_activation_without_waiting_for_three_focus_samples(self):
        presentation = native.WindowPresentation(continuous=True)
        with (patch.object(presentation, '_activate', return_value='ready') as activate,
              patch.object(presentation, '_refresh', side_effect=['window_not_frontmost', 'ready', 'ready']),
              patch.object(native.asyncio, 'sleep', AsyncMock()),
              patch.object(presentation, 'pause', AsyncMock()) as pause):
            self.assertEqual(await presentation.activate(42), 'ready')
        self.assertEqual(activate.call_count, 2)
        pause.assert_not_awaited()

    async def test_background_window_remains_authorized_without_polling_focus_changes(self):
        presentation, frame = self.presentation(foreground=False)
        with patch.object(presentation, '_activate') as activate:
            self.assertEqual(await presentation.refresh(), 'ready')
        activate.assert_not_called()
        self.assertIsNone(presentation.paused_reason)
        frame.show.assert_not_called()
        frame.hide.assert_called_with(presentation)

    async def test_input_restores_exact_confirmed_id_after_switching_spaces_or_minimizing(self):
        presentation, _ = self.presentation(visible=False, minimized=True)
        with patch.object(presentation, 'activate', AsyncMock(return_value='ready')) as activate:
            self.assertEqual(await presentation.focus_for_input(), 'ready')
        activate.assert_awaited_once_with(42)

    async def test_already_focused_input_does_not_repeat_activation(self):
        presentation, _ = self.presentation(foreground=True)
        with patch.object(presentation, 'activate', AsyncMock()) as activate:
            self.assertEqual(await presentation.focus_for_input(), 'ready')
        activate.assert_not_awaited()

    async def test_manual_pause_cannot_be_cleared_by_polling_or_incoming_input(self):
        presentation, _ = self.presentation()
        await presentation.pause()
        with patch.object(presentation, 'activate', AsyncMock()) as activate:
            self.assertEqual(await presentation.refresh(), 'paused_by_sharer')
            self.assertEqual(await presentation.focus_for_input(), 'paused_by_sharer')
        activate.assert_not_awaited()

    async def test_missing_window_or_reused_id_never_selects_another_target(self):
        presentation, _ = self.presentation()
        for target in (None, info(pid=999)):
            with (patch.object(native, 'target_info', return_value=target),
                  patch.object(presentation, 'activate', AsyncMock()) as activate):
                self.assertEqual(await presentation.focus_for_input(), 'window_unavailable')
            activate.assert_not_awaited()


class Socket:
    remote_address = ('127.0.0.1', 1234)
    state = SimpleNamespace(name='OPEN')

    def __init__(self, messages):
        self.messages, self.sent = messages, []

    async def send(self, raw):
        self.sent.append(json.loads(raw))

    async def __aiter__(self):
        for message in self.messages:
            yield json.dumps(message)


class ContinuousProtocolTests(unittest.IsolatedAsyncioTestCase):
    def setup_socket(self, messages):
        socket = Socket([dict(type='surface.select')] + messages)
        presentation = Mock(continuous=True, activate=AsyncMock(return_value='ready'),
                            refresh=AsyncMock(return_value='ready'), focus_for_input=AsyncMock(return_value='ready'),
                            pause=AsyncMock(return_value='paused_by_sharer'), close=AsyncMock())
        selected = dict(id=42, kind='window', x=10, y=20, width=400, height=300)
        stack = ExitStack()
        self.addCleanup(stack.close)
        stack.enter_context(patch.object(server, 'select_window', AsyncMock(return_value=42)))
        stack.enter_context(patch.object(server, 'WindowPresentation', return_value=presentation))
        stack.enter_context(patch.object(server._move_pump, 'start'))
        stack.enter_context(patch.object(server.keyboard, 'release_all'))
        stack.enter_context(patch.object(server.mouse, 'match_captured_surface', return_value=selected))
        return socket, presentation

    async def test_covered_hover_is_dropped_then_click_restores_target_without_resume_loop(self):
        socket, presentation = self.setup_socket([
            dict(type='surface.match', surface='window', width=800, height=600, id=42, foregroundControl=True),
            dict(type='mouse.move', surfaceId=42, nx=.5, ny=.5, x=210, y=170),
            dict(type='mouse.click', surfaceId=42, nx=.5, ny=.5, x=210, y=170),
        ])
        with (patch.object(server.mouse, 'window_control_state', side_effect=[
                ('window_obscured', info()['kCGWindowBounds']),
                ('window_obscured', info()['kCGWindowBounds']),
                ('ready', info()['kCGWindowBounds'])]),
              patch.object(server.mouse, 'click') as click):
            await server.handle_client(socket)
        presentation.focus_for_input.assert_awaited_once()
        presentation.pause.assert_not_awaited()
        refresh = next(r for r in socket.sent if r.get('type') == 'surface.match')
        self.assertTrue(refresh['controlAllowed'])
        self.assertTrue(any(r.get('type') == 'mouse.move' and r.get('dropped') for r in socket.sent))
        click.assert_called_once_with(210.0, 170.0, button='left', window_id=42, clicks=1)

    async def test_still_obscured_click_never_reaches_desktop_or_covering_window(self):
        socket, presentation = self.setup_socket([
            dict(type='mouse.click', surfaceId=42, nx=.5, ny=.5, x=210, y=170)])
        with (patch.object(server.mouse, 'window_control_state', return_value=('window_obscured', info()['kCGWindowBounds'])),
              patch.object(server.mouse, 'click') as click):
            await server.handle_client(socket)
        click.assert_not_called()
        presentation.pause.assert_not_awaited()
        self.assertEqual(socket.sent[-1]['pauseReason'], 'preparing_window')

    async def test_keyboard_cannot_type_in_another_window_after_failed_focus(self):
        socket, presentation = self.setup_socket([
            dict(type='key.down', surfaceId=42, code='KeyA', key='a', modifiers=[])])
        with (patch.object(server.mouse, 'window_control_state', return_value=('ready', info()['kCGWindowBounds'])),
              patch.object(server.mouse, 'window_keyboard_focus_state', return_value='window_not_frontmost'),
              patch.object(server.keyboard, 'down') as down):
            await server.handle_client(socket)
        down.assert_not_called()
        presentation.pause.assert_not_awaited()
        self.assertEqual(socket.sent[-1]['pauseReason'], 'preparing_window')

    async def test_wrong_target_id_is_rejected_before_focus_changes(self):
        socket, presentation = self.setup_socket([
            dict(type='mouse.click', surfaceId=99, nx=.5, ny=.5, x=210, y=170)])
        with patch.object(server.mouse, 'click') as click:
            await server.handle_client(socket)
        presentation.focus_for_input.assert_not_awaited()
        click.assert_not_called()
        self.assertFalse(socket.sent[-1]['ok'])

    async def test_disconnection_during_restore_discards_waiting_click(self):
        socket, presentation = self.setup_socket([
            dict(type='mouse.click', surfaceId=42, nx=.5, ny=.5, x=210, y=170)])

        async def restore():
            socket.state = SimpleNamespace(name='CLOSED')
            return 'ready'

        presentation.focus_for_input.side_effect = restore
        with patch.object(server.mouse, 'click') as click:
            await server.handle_client(socket)
        click.assert_not_called()

    async def test_keyboard_focus_is_verified_after_restoring_confirmed_window(self):
        socket, presentation = self.setup_socket([
            dict(type='key.down', surfaceId=42, code='KeyA', key='a', modifiers=[])])
        with (patch.object(server.mouse, 'window_control_state', return_value=('ready', info()['kCGWindowBounds'])),
              patch.object(server.mouse, 'window_keyboard_focus_state', return_value='ready') as focus,
              patch.object(server.keyboard, 'down') as down):
            await server.handle_client(socket)
        presentation.focus_for_input.assert_awaited_once()
        focus.assert_called_once_with(42, .5, .5)
        down.assert_called_once_with('KeyA', [])
