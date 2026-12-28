"""One nonblocking writer per Windows user, independent of cwd and artifact path."""

from contextlib import contextmanager
from threading import local

import win32api
import win32con
import win32event
import win32security
import winerror


class WriterBusy(FileExistsError):
    """Another session already owns the Windows profile."""


def _name():
    token = win32security.OpenProcessToken(
        win32api.GetCurrentProcess(), win32con.TOKEN_QUERY
    )
    try:
        sid, _ = win32security.GetTokenInformation(token, win32security.TokenUser)
    finally:
        token.Close()
    return "Global\\Proteus89MCP.Writer." + win32security.ConvertSidToStringSid(sid)


class Lease:
    """The kernel releases the last handle on process exit, including abrupt exit.

    A named event is used for its atomic create-or-open semantics only. Unlike a
    mutex its lifetime is independent of the thread serving each MCP request.
    """

    def __init__(self):
        handle = win32event.CreateEvent(None, True, False, _name())
        if win32api.GetLastError() == winerror.ERROR_ALREADY_EXISTS:
            handle.Close()
            raise WriterBusy("Windows profile already has a Proteus writer")
        self.handle = handle

    def close(self):
        self.handle.Close()


_scope = local()


@contextmanager
def writer(lease=None, *, independent=False):
    """Borrow only inside synchronous nested helpers, never across MCP calls."""
    previous = getattr(_scope, "lease", None)
    if not independent and lease is None:
        lease = previous
    owned = lease is None
    current = Lease() if owned else lease
    _scope.lease = current
    try:
        yield
    finally:
        _scope.lease = previous
        if owned:
            current.close()
