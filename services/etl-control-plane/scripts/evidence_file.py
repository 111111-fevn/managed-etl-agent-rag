"""Copy immutable evidence bytes while allowing concurrent atomic replacement."""
import os
import time
from pathlib import Path


def read_evidence_bytes(path):
    """Read current bytes; Windows opens share delete with one 50ms collision budget."""
    path = Path(path)
    if os.name != 'nt':
        return path.read_bytes()
    import ctypes
    import msvcrt
    from ctypes import wintypes
    kernel = ctypes.WinDLL('kernel32', use_last_error=True)
    kernel.CreateFileW.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD,
                                  ctypes.c_void_p, wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE]
    kernel.CreateFileW.restype = wintypes.HANDLE
    kernel.CloseHandle.argtypes = [wintypes.HANDLE]
    # ReplaceFileW has a brief open collision (2/32). One fixed budget, no cache.
    deadline = time.monotonic() + .05
    previous_error = None
    while True:
        if previous_error is not None and time.monotonic() >= deadline:
            raise previous_error
        handle = kernel.CreateFileW(str(path), 0x80000000, 7, None, 3, 0x80, None)
        if handle != ctypes.c_void_p(-1).value:
            if previous_error is not None and time.monotonic() >= deadline:
                kernel.CloseHandle(handle)
                raise previous_error
            break
        error = ctypes.WinError(ctypes.get_last_error())
        remaining = deadline - time.monotonic()
        if error.winerror not in (2, 32) or remaining <= 0:
            raise error
        previous_error = error
        time.sleep(min(.001, remaining))
    try:
        descriptor = msvcrt.open_osfhandle(handle, os.O_RDONLY | os.O_BINARY)
    except BaseException:
        kernel.CloseHandle(handle)
        raise
    # open_osfhandle transferred ownership; fdopen owns it only on success.
    try:
        stream = os.fdopen(descriptor, 'rb')
    except BaseException:
        os.close(descriptor)
        raise
    with stream:
        return stream.read()


def atomic_replace(source, destination):
    """Replace an existing Windows file with delete-sharing; never mask denials."""
    source, destination = Path(source), Path(destination)
    if os.name != 'nt':
        source.replace(destination)
        return
    import ctypes
    from ctypes import wintypes
    kernel = ctypes.WinDLL('kernel32', use_last_error=True)
    kernel.ReplaceFileW.argtypes = [wintypes.LPCWSTR, wintypes.LPCWSTR, wintypes.LPCWSTR,
                                   wintypes.DWORD, ctypes.c_void_p, ctypes.c_void_p]
    kernel.ReplaceFileW.restype = wintypes.BOOL
    if kernel.ReplaceFileW(str(destination), str(source), None, 0, None, None):
        return
    error = ctypes.WinError(ctypes.get_last_error())
    if error.winerror != 2:
        raise error
    # First publication only. A missing source or any other stat failure propagates.
    source.stat()
    try:
        destination.stat()
    except FileNotFoundError:
        source.replace(destination)
        return
    raise error


def copy_atomic(source, destination):
    """Preserve original evidence bytes and fail without replacing on read errors."""
    destination = Path(destination)
    temporary = destination.with_name(destination.name + '.hosttmp')
    try:
        raw = read_evidence_bytes(source)
        temporary.write_bytes(raw)
        atomic_replace(temporary, destination)
    finally:
        temporary.unlink(missing_ok=True)
