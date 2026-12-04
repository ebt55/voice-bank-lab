"""Keep the host awake only for the lifetime of a measured Windows run."""
from contextlib import contextmanager
from datetime import datetime
import os


@contextmanager
def keep_awake():
    if os.name != "nt":
        yield
        return
    import ctypes
    continuous = 0x80000000
    system_required = 1
    set_state = ctypes.windll.kernel32.SetThreadExecutionState
    set_state.argtypes = [ctypes.c_uint32]
    set_state.restype = ctypes.c_uint32
    prior = set_state(continuous | system_required)
    if not prior:
        raise OSError("Windows could not grant a scoped keep-awake request")
    try:
        yield
    finally:
        set_state(prior | continuous)



def cutoff(value):
    moment = datetime.fromisoformat(value)
    if moment.tzinfo is None:
        raise ValueError("A cutoff needs a UTC offset")
    return moment
