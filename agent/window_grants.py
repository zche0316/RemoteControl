"""In-memory, exclusive resume credentials for locally confirmed windows."""
import secrets
import time


def control_context(data):
    values = tuple(data.get(key, '') for key in ('meeting', 'controlId', 'captureId'))
    if not all(isinstance(value, str) and len(value) <= 256 for value in values):
        return None
    return values if values[1] and values[2] else None


class WindowGrants:
    def __init__(self, ttl=60, clock=time.monotonic):
        self.ttl, self.clock, self.entries = ttl, clock, {}

    def prune(self):
        now = self.clock()
        for token, entry in list(self.entries.items()):
            if entry['expires'] is not None and entry['expires'] <= now:
                self.entries.pop(token, None)

    def issue(self, context, owner, presentation, surface):
        self.prune()
        if context is None or not isinstance(presentation.pid, int) or presentation.window is None:
            return None
        if len(self.entries) >= 128:
            self.entries.pop(next(iter(self.entries)))
        token = secrets.token_urlsafe(32)
        self.entries[token] = dict(context=context, owner=owner, presentation=presentation,
                                   surface=dict(surface), pid=presentation.pid, expires=None)
        return token

    def revoke(self, token):
        self.entries.pop(token, None)

    def detach(self, token, owner, code):
        entry = self.entries.get(token)
        if entry is None or entry['owner'] is not owner:
            return
        if code in (1000, 1001, 4000):
            self.revoke(token)
        else:
            entry.update(owner=None, expires=self.clock() + self.ttl)

    def claim(self, token, context, owner):
        self.prune()
        entry = self.entries.get(token) if isinstance(token, str) else None
        if entry is None or context is None or entry['context'] != context:
            return 'invalid', None
        if entry['owner'] is not None:
            return 'busy', None
        entry.update(owner=owner, expires=None)
        return 'ready', entry
