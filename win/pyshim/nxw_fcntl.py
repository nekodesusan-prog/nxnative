# fcntl.flock for Windows, which has no fcntl module: the shim (sitecustomize.py) registers this module as fcntl, so upstream's tools that lock with flock
# (dm/tools/shader_cache.py, tree_tar.py, scripts/regress.py ...) import and run unchanged. flock's semantics, on LockFileEx:
#   - one lock per open file (handle), shared or exclusive; another handle, in this process or another, conflicts as another open file description does under flock
#   - LOCK_NB: BlockingIOError (EAGAIN) when it would wait; LOCK_UN releases; a new LOCK_SH / LOCK_EX on a handle that holds a lock replaces it (released first, as flock may)
#   - the locked byte lies far beyond any file's end, so reads and writes of the file itself are never blocked (Windows byte-range locks are mandatory)
#   - a handle LockFileEx refuses (a directory: os.open of a folder, which sitecustomize.py allows) raises OSError, which callers take as "no flock on this drive"
import ctypes, errno, msvcrt
from ctypes import wintypes

LOCK_SH, LOCK_EX, LOCK_NB, LOCK_UN = 1, 2, 4, 8
_k32 = ctypes.WinDLL('kernel32', use_last_error=True)


class _OVERLAPPED(ctypes.Structure):
    _fields_ = [('Internal', ctypes.c_void_p), ('InternalHigh', ctypes.c_void_p), ('Offset', wintypes.DWORD), ('OffsetHigh', wintypes.DWORD), ('hEvent', wintypes.HANDLE)]


_k32.LockFileEx.argtypes = [wintypes.HANDLE, wintypes.DWORD, wintypes.DWORD, wintypes.DWORD, wintypes.DWORD, ctypes.POINTER(_OVERLAPPED)]
_k32.UnlockFileEx.argtypes = [wintypes.HANDLE, wintypes.DWORD, wintypes.DWORD, wintypes.DWORD, ctypes.POINTER(_OVERLAPPED)]
_EXCLUSIVE, _FAIL_IMMEDIATELY = 2, 1
_ERROR_LOCK_VIOLATION, _ERROR_IO_PENDING = 33, 997


def _ov():
    o = _OVERLAPPED(); o.Offset = 0; o.OffsetHigh = 0x7FFFFFF0   # one byte at 0x7FFFFFF0_00000000: past the end of any real file
    return o


def _handle(fd):
    if hasattr(fd, 'fileno'): fd = fd.fileno()
    return msvcrt.get_osfhandle(fd)


def flock(fd, operation):
    h = _handle(fd)
    # Release what this handle holds first (fails harmlessly when it holds nothing): flock converts a lock, where LockFileEx would stack a second one on the same byte
    _k32.UnlockFileEx(h, 0, 1, 0, ctypes.byref(_ov()))
    if operation & LOCK_UN: return None
    want = LOCK_EX if operation & LOCK_EX else LOCK_SH if operation & LOCK_SH else None
    if want is None: raise OSError(errno.EINVAL, 'flock: LOCK_SH, LOCK_EX or LOCK_UN')
    flags = (_EXCLUSIVE if want == LOCK_EX else 0) | (_FAIL_IMMEDIATELY if operation & LOCK_NB else 0)
    if not _k32.LockFileEx(h, flags, 0, 1, 0, ctypes.byref(_ov())):
        e = ctypes.get_last_error()
        if e in (_ERROR_LOCK_VIOLATION, _ERROR_IO_PENDING): raise BlockingIOError(errno.EAGAIN, 'Resource temporarily unavailable')
        raise OSError(errno.EINVAL, f'flock: LockFileEx failed (Windows error {e})')
    return None


def lockf(fd, cmd, len=0, start=0, whence=0):   # the same whole-file lock under lockf's names (F_LOCK / F_TLOCK / F_ULOCK)
    return flock(fd, LOCK_UN if cmd == 0 else LOCK_EX | (LOCK_NB if cmd == 2 else 0))
F_ULOCK, F_LOCK, F_TLOCK = 0, 1, 2
