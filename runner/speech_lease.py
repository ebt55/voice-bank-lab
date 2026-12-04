"""Process-lifetime shared speech leases and exclusive project billing transitions."""

from contextlib import closing, contextmanager
import os
from pathlib import Path
import sqlite3


@contextmanager
def project_lock(ledger, *, exclusive=False):
    path = Path(getattr(ledger,"path",ledger)).resolve()
    with (path.parent/".project-speech.lock").open("a+b") as handle:
        if os.name=="nt":
            import ctypes
            from ctypes import wintypes
            import msvcrt
            class Overlapped(ctypes.Structure):
                _fields_=[("Internal",ctypes.c_size_t),("InternalHigh",ctypes.c_size_t),
                          ("Offset",wintypes.DWORD),("OffsetHigh",wintypes.DWORD),("hEvent",wintypes.HANDLE)]
            kernel=ctypes.WinDLL("kernel32",use_last_error=True)
            lock=kernel.LockFileEx
            release=kernel.UnlockFileEx
            ptr=ctypes.POINTER(Overlapped)
            lock.argtypes=[wintypes.HANDLE,wintypes.DWORD,wintypes.DWORD,wintypes.DWORD,wintypes.DWORD,ptr]
            release.argtypes=[wintypes.HANDLE,wintypes.DWORD,wintypes.DWORD,wintypes.DWORD,ptr]
            os_handle=msvcrt.get_osfhandle(handle.fileno())
            location=Overlapped()
            if not lock(os_handle,1 | (2 if exclusive else 0),0,1,0,ctypes.byref(location)):
                raise ValueError("Project speech is active or a billing observation is in progress")
            try:
                yield
            finally:
                release(os_handle,0,1,0,ctypes.byref(location))
        else:
            import fcntl
            try:
                fcntl.flock(handle,fcntl.LOCK_NB | (fcntl.LOCK_EX if exclusive else fcntl.LOCK_SH))
            except BlockingIOError:
                raise ValueError("Project speech is active or a billing observation is in progress") from None
            try:
                yield
            finally:
                fcntl.flock(handle,fcntl.LOCK_UN)


def check_ticket(db,ticket):
    owner=db.execute("SELECT window_id FROM owner_tickets WHERE ticket=?",(ticket,)).fetchone()
    active=db.execute("SELECT id,state FROM owner_windows WHERE state IN ('open','ready')").fetchone()
    if (active and (not owner or active!=(owner[0],"open"))) or (owner and not active):
        raise ValueError("Speech ticket is outside the active measured billing window")


@contextmanager
def provider_lease(ledger,ticket):
    path=Path(getattr(ledger,"path",ledger)).resolve(strict=True)
    with project_lock(path):
        with closing(sqlite3.connect(path.as_uri()+"?mode=ro",uri=True)) as db:
            check_ticket(db,ticket)
            if not db.execute("SELECT 1 FROM spend WHERE ticket=? AND reserved_dg>0 AND state='reserved'",(ticket,)).fetchone():
                raise ValueError("The live speech provider requires a reserved speech ticket")
        yield
