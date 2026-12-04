# dm/tools/proc_group.py on Windows: upstream runs every pipeline step (build_ipa_from_nsp.py run, patch_nso.py's parallel rewrite) in a POSIX process group of its own, stopped whole
# with os.killpg and read through selectors on its output pipe. Windows has neither process groups nor select() on pipes, so install() replaces the three places that need them,
# keeping the module's behaviour (its docstring) as near as Windows allows:
#   members(pgid)   the live processes of the tree the direct child leads (a Toolhelp snapshot: the child and every descendant, followed by parent pid)
#   Group._signal   SIGSTOP / SIGCONT suspend / resume the tree (NtSuspendProcess / NtResumeProcess); any other signal ends it (TerminateProcess): Windows has no
#                   SIGTERM or SIGINT to deliver to another console process, so the grace period passes at once
#   Group.lines     the output read by a thread instead of selectors: the same lines, the same drain rule after the direct child's exit
import codecs, ctypes, io, locale, os, queue, signal, threading, time
from ctypes import wintypes

_k32 = ctypes.WinDLL('kernel32', use_last_error=True)
_ntdll = ctypes.WinDLL('ntdll')


class _PE32(ctypes.Structure):
    _fields_ = [('dwSize', wintypes.DWORD), ('cntUsage', wintypes.DWORD), ('th32ProcessID', wintypes.DWORD), ('th32DefaultHeapID', ctypes.c_void_p),
                ('th32ModuleID', wintypes.DWORD), ('cntThreads', wintypes.DWORD), ('th32ParentProcessID', wintypes.DWORD), ('pcPriClassBase', ctypes.c_long),
                ('dwFlags', wintypes.DWORD), ('szExeFile', ctypes.c_wchar * 260)]


_k32.CreateToolhelp32Snapshot.restype = wintypes.HANDLE
_k32.CreateToolhelp32Snapshot.argtypes = [wintypes.DWORD, wintypes.DWORD]
_k32.Process32FirstW.argtypes = _k32.Process32NextW.argtypes = [wintypes.HANDLE, ctypes.POINTER(_PE32)]
_k32.OpenProcess.restype = wintypes.HANDLE
_k32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
_k32.TerminateProcess.argtypes = [wintypes.HANDLE, wintypes.UINT]
_k32.CloseHandle.argtypes = [wintypes.HANDLE]
_ntdll.NtSuspendProcess.argtypes = _ntdll.NtResumeProcess.argtypes = [wintypes.HANDLE]
_INVALID = wintypes.HANDLE(-1).value
_TERMINATE, _SUSPEND_RESUME = 0x0001, 0x0800
SIGKILL, SIGSTOP, SIGCONT = getattr(signal, 'SIGKILL', 9), getattr(signal, 'SIGSTOP', 19), getattr(signal, 'SIGCONT', 18)


def _snapshot():   # [(pid, parent pid, name)] of every live process
    h = _k32.CreateToolhelp32Snapshot(2, 0)   # TH32CS_SNAPPROCESS
    if not h or h == _INVALID: return []
    out = []
    try:
        e = _PE32(); e.dwSize = ctypes.sizeof(_PE32)
        ok = _k32.Process32FirstW(h, ctypes.byref(e))
        while ok:
            out.append((e.th32ProcessID, e.th32ParentProcessID, e.szExeFile))
            ok = _k32.Process32NextW(h, ctypes.byref(e))
    finally: _k32.CloseHandle(h)
    return out


def members(pgid):
    """[(pid, name)] of the live processes in the tree pgid leads: pgid itself while it runs, and its descendants (also after pgid's own exit: their parent pid still names it)"""
    procs = _snapshot()
    kids = {}
    for pid, ppid, name in procs:
        if pid != ppid: kids.setdefault(ppid, []).append((pid, name))
    names = {pid: name for pid, _, name in procs}
    out, todo, seen = [], [pgid], set()
    while todo:
        p = todo.pop()
        if p in seen: continue
        seen.add(p)
        if p in names: out.append((p, names[p]))
        todo += [c for c, _ in kids.get(p, [])]
    return out


def _each(pids, access, fn):
    for pid in pids:
        h = _k32.OpenProcess(access, False, pid)
        if not h: continue
        try: fn(h)
        finally: _k32.CloseHandle(h)


def _signal(self, sig):
    if self.p.returncode is not None and not members(self.pgid): return
    pids = [pid for pid, _ in members(self.pgid)]
    if sig == 0: return
    if sig == SIGSTOP: _each(pids, _SUSPEND_RESUME, _ntdll.NtSuspendProcess); return
    if sig == SIGCONT: _each(pids, _SUSPEND_RESUME, _ntdll.NtResumeProcess); return
    _each(reversed(pids), _TERMINATE, lambda h: _k32.TerminateProcess(h, 1))   # the descendants first: a parent that sees its child die does not start another


def lines(self):
    """proc_group.Group.lines with a reader thread in place of selectors (select() on Windows takes sockets only)"""
    out = self.p.stdout
    assert out is not None, 'lines() reads a group started with stdout=PIPE'
    fd = out.fileno()
    q = queue.Queue()
    def reader():
        try:
            while True:
                data = os.read(fd, 65536)
                q.put(data)
                if not data: return
        except OSError: q.put(b'')
    threading.Thread(target=reader, daemon=True, name='proc_group lines').start()
    dec = io.IncrementalNewlineDecoder(codecs.getincrementaldecoder(locale.getpreferredencoding(False))(errors='replace'), translate=True)
    buf, end, stopped = '', None, False
    while True:
        try: data = q.get(timeout=0.1)
        except queue.Empty: data = None
        if data is not None:
            if not data: break
            buf += dec.decode(data)
            *done, buf = buf.split('\n')
            for line in done: yield line + '\n'
        if end is None and self.p.poll() is not None: end = time.monotonic() + self.drain
        if end is not None and time.monotonic() >= end:
            self.stragglers += members(self.pgid) if not stopped else []
            if stopped or not self.stragglers:
                self.stragglers.append((None, 'a process outside the group holding its output')); break
            self.stop(); stopped, end = True, time.monotonic() + 2.0
    buf += dec.decode(b'', final=True)
    if buf: yield buf


def install(mod):
    """Patch an imported proc_group module in place (its Group, stop_all and run_parallel look members up in the module at call time)"""
    if getattr(mod, '_nxw_windows', False): return
    mod.members = members
    mod.Group._signal = _signal
    mod.Group.lines = lines
    mod._nxw_windows = True
