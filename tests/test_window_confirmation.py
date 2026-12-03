import asyncio
import json
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

from agent import server
from agent.macos import window_picker


class Socket:
    remote_address = ('127.0.0.1', 1234)
    state = SimpleNamespace(name='OPEN')

    def __init__(self, messages):
        self.messages = messages
        self.sent = []

    async def send(self, raw):
        self.sent.append(json.loads(raw))

    async def __aiter__(self):
        for message in self.messages:
            yield json.dumps(message)


class ConfirmationProtocolTests(unittest.IsolatedAsyncioTestCase):
    async def test_local_confirmation_pins_id_even_when_dimensions_are_identical(self):
        selected = dict(id=42, kind='window', x=10, y=20, width=735, height=860)
        socket = Socket([
            dict(type='surface.select', id=99),  # Browser cannot nominate the ID.
            dict(type='surface.match', surface='window', width=1470, height=1720,
                 foregroundControl=True),
            dict(type='surface.match', surface='window', width=1470, height=1720,
                 id=99, foregroundControl=True),
        ])
        presentation = Mock(activate=AsyncMock(return_value='ready'),
                            refresh=AsyncMock(return_value='ready'), close=AsyncMock())
        with (patch.object(server, 'select_window', AsyncMock(return_value=42)) as choose,
              patch.object(server, 'WindowPresentation', return_value=presentation),
              patch.object(server._move_pump, 'start'),
              patch.object(server.keyboard, 'release_all'),
              patch.object(server.mouse, 'match_captured_surface', return_value=selected) as match,
              patch.object(server.mouse, 'window_control_state', return_value=('ready', {}))):
            await server.handle_client(socket)
        choose.assert_awaited_once_with(socket)
        self.assertEqual(match.call_args_list[0].args, ('window', 0, 0, 42))
        self.assertTrue(all(call.args[-1] == 42 for call in match.call_args_list))
        replies = [r for r in socket.sent if r.get('type') == 'surface.select']
        self.assertEqual(replies[0]['pauseReason'], 'window_selection_pending')
        self.assertEqual(replies[1]['id'], 42)
        self.assertTrue(replies[1]['controlAllowed'])
        self.assertFalse(socket.sent[-1]['ok'])

    async def test_unconfirmed_client_cannot_match_by_size_or_supply_window_id(self):
        socket = Socket([dict(type='surface.match', surface='window', width=735,
                              height=860, id=42, foregroundControl=True)])
        with (patch.object(server._move_pump, 'start'),
              patch.object(server.keyboard, 'release_all'),
              patch.object(server.mouse, 'match_captured_surface') as match):
            await server.handle_client(socket)
        match.assert_not_called()
        self.assertEqual(socket.sent[-1]['pauseReason'], 'window_selection_required')

    async def test_cancel_does_not_enable_input_or_select_by_dimensions(self):
        socket = Socket([dict(type='surface.select'),
                         dict(type='mouse.click', surfaceId=42, x=10, y=20, nx=.5, ny=.5)])
        with (patch.object(server, 'select_window', AsyncMock(return_value=None)),
              patch.object(server._move_pump, 'start'),
              patch.object(server.keyboard, 'release_all'),
              patch.object(server.mouse, 'match_captured_surface') as match,
              patch.object(server.mouse, 'click') as click):
            await server.handle_client(socket)
        match.assert_not_called()
        click.assert_not_called()
        self.assertEqual(socket.sent[-2]['pauseReason'], 'window_selection_required')
        self.assertFalse(socket.sent[-1]['ok'])

    async def test_closed_connection_cannot_activate_after_confirmation(self):
        socket = Socket([dict(type='surface.select')])
        socket.state = SimpleNamespace(name='CLOSED')
        presentation = Mock(activate=AsyncMock(), close=AsyncMock())
        with (patch.object(server, 'select_window', AsyncMock(return_value=42)),
              patch.object(server, 'WindowPresentation', return_value=presentation),
              patch.object(server._move_pump, 'start'),
              patch.object(server.keyboard, 'release_all')):
            await server.handle_client(socket)
        presentation.activate.assert_not_awaited()


class PickerLifecycleTests(unittest.IsolatedAsyncioTestCase):
    async def test_disconnect_dismisses_dialog_without_confirmation(self):
        closed = asyncio.Event()
        socket = Mock(wait_closed=closed.wait)
        picker = Mock()
        picker.panel = Mock()
        factory = Mock()
        factory.alloc.return_value.init.return_value.showWithWindows_result_.return_value = picker

        async def main(callback):
            value = callback()
            closed.set()
            return value

        window_picker._active_picker = None
        with (patch.object(window_picker, 'on_main', side_effect=main),
              patch.object(window_picker, 'WindowPicker', factory),
              patch.object(window_picker, 'selectable_windows', return_value=[{'id': 42}])):
            result = await window_picker.select_window(socket)
        self.assertIsNone(result)
        picker.panel.close.assert_called_once()
        self.assertIsNone(window_picker._active_picker)
