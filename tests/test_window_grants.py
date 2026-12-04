import json
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch
from agent.window_grants import WindowGrants, control_context
from agent import server
from agent.macos import shared_window


CONTEXT = ('meeting-test', 'control-test', 'capture-test')
SURFACE = dict(id=42, kind='window', x=10, y=20, width=400, height=300)


class GrantTests(unittest.TestCase):
    def setUp(self):
        self.now = 0
        self.store = WindowGrants(clock=lambda: self.now)
        self.original = object()
        self.presentation = SimpleNamespace(pid=100, window=object())
        self.token = self.store.issue(CONTEXT, self.original, self.presentation, SURFACE)

    def test_active_grant_cannot_be_taken_over(self):
        self.assertEqual(self.store.claim(self.token, CONTEXT, object())[0], 'busy')

    def test_short_disconnect_resumes_only_same_control_and_capture(self):
        self.store.detach(self.token, self.original, 1006)
        for wrong in (('other', *CONTEXT[1:]), (CONTEXT[0], 'other', CONTEXT[2]), (*CONTEXT[:2], 'other')):
            self.assertEqual(self.store.claim(self.token, wrong, object())[0], 'invalid')
        state, entry = self.store.claim(self.token, CONTEXT, object())
        self.assertEqual(state, 'ready')
        self.assertIs(entry['presentation'], self.presentation)

    def test_normal_close_menu_disconnect_and_expiry_revoke(self):
        for code in (1000, 1001, 4000):
            token = self.store.issue(CONTEXT, self.original, self.presentation, SURFACE)
            self.store.detach(token, self.original, code)
            self.assertEqual(self.store.claim(token, CONTEXT, object())[0], 'invalid')
        self.store.detach(self.token, self.original, 1006)
        self.now = 61
        self.assertEqual(self.store.claim(self.token, CONTEXT, object())[0], 'invalid')

    def test_lost_resume_reply_can_retry_without_double_ownership(self):
        self.store.detach(self.token, self.original, 1006)
        next_owner = object()
        self.assertEqual(self.store.claim(self.token, CONTEXT, next_owner)[0], 'ready')
        self.store.detach(self.token, self.original, 1000)  # stale cleanup cannot revoke new ownership
        self.assertEqual(self.store.claim(self.token, CONTEXT, object())[0], 'busy')
        self.store.detach(self.token, next_owner, 1006)
        self.assertEqual(self.store.claim(self.token, CONTEXT, object())[0], 'ready')

    def test_context_requires_both_capture_and_control_identifiers(self):
        self.assertIsNone(control_context(dict(meeting='test')))
        self.assertEqual(control_context(dict(zip(('meeting','controlId','captureId'), CONTEXT))), CONTEXT)


class Socket:
    state = SimpleNamespace(name='OPEN')
    remote_address = ('127.0.0.1', 1234)
    def __init__(self, messages, code=1006):
        self.messages, self.sent, self.close_code = messages, [], code
    async def send(self, raw): self.sent.append(json.loads(raw))
    async def __aiter__(self):
        for message in self.messages: yield json.dumps(message)


class ResumeProtocolTests(unittest.IsolatedAsyncioTestCase):
    async def run_flow(self, pid=100, manual_pause=False):
        store = WindowGrants()
        p = Mock(continuous=True, pid=100, window=object(), paused_reason='paused_by_sharer' if manual_pause else None,
                 activate=AsyncMock(return_value='ready'), restore_paused=AsyncMock(return_value='paused_by_sharer'),
                 close=AsyncMock())
        identify = dict(type='session.identify', **dict(zip(('meeting','controlId','captureId'), CONTEXT)))
        first = Socket([identify, dict(type='surface.select')])
        with (patch.object(server, '_window_grants', store),
              patch.object(server, 'WindowPresentation', return_value=p),
              patch.object(server, 'select_window', AsyncMock(return_value=42)) as choose,
              patch.object(server._move_pump, 'start'),
              patch.object(server.keyboard, 'release_all'),
              patch.object(server.mouse, 'match_captured_surface', return_value=SURFACE),
              patch.object(shared_window, 'target_info', return_value={'kCGWindowOwnerPID':pid})):
            await server.handle_client(first)
            token = next(r['resumeToken'] for r in first.sent if r.get('type') == 'surface.select' and r.get('ok'))
            p.activate.reset_mock()
            second = Socket([identify, dict(type='surface.resume', resumeToken=token)], code=1000)
            await server.handle_client(second)
        choose.assert_awaited_once()
        return second, p

    async def test_abnormal_disconnect_restores_without_native_picker(self):
        socket, p = await self.run_flow()
        reply = next(r for r in socket.sent if r.get('type') == 'surface.resume')
        self.assertTrue(reply['controlAllowed'])
        self.assertEqual(reply['id'], 42)
        p.activate.assert_awaited_once_with(42)

    async def test_reused_window_id_from_other_process_cannot_resume(self):
        socket, p = await self.run_flow(pid=999)
        self.assertEqual(socket.sent[-1]['pauseReason'], 'window_selection_required')
        p.activate.assert_not_awaited()

    async def test_manual_pause_survives_reconnection(self):
        socket, p = await self.run_flow(manual_pause=True)
        self.assertEqual(socket.sent[-1]['pauseReason'], 'paused_by_sharer')
        p.activate.assert_not_awaited()
        p.restore_paused.assert_awaited_once()
