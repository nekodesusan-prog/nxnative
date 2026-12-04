# Loaded by every Python the Windows driver starts (win/build_ipa_windows.py puts win/pyshim first on PYTHONPATH), including the child Pythons the pipeline spawns
# (patch_nso.py workers, dmsh_build.py through own_compilers.py, settings.py, ...). It leaves the upstream sources untouched and rewrites, at the subprocess boundary only,
# the commands that name macOS tools:
#   xcrun ...                          → python win/xcrun.py ...            (Metal Developer Tools for Windows, LLVM)
#   .../dmsh_xlate_bin/dmsh_xlate ...  → dotnet .../dmsh_xlate.dll ...      (the committed executable is a Mach-O; the DLLs are the same sources built for .NET, win/README.md)
#   .../nx_extract_bin/nx_extract ...  → dotnet .../nx_extract.dll ...      (likewise for the NSP extractor)
#   which <tool>                       → shutil.which                       (dmsh_chain.py fingerprints spirv-cross through `which`)
#   bash .../dm/ios/tools/build_ipa.sh → python win/build_app.py            (the Xcode build, replaced by the LLVM build)
#   python3 ...                        → this Python
# It also makes ctypes.CDLL(None) (macOS's "the process itself", used to look up clonefile) return an empty library instead of raising, so the
# modules that probe for APFS clones import and fall back to plain copies, and (Windows) provides fcntl.flock on LockFileEx (nxw_fcntl.py).
import os, sys
# On Linux the driver sets NXW_LINUX: the same mappings hold there (no xcrun, no Xcode, a Mach-O translator apphost), with the Metal tools run under Wine (toolchain.cmd)
if (os.name == 'nt' or os.environ.get('NXW_LINUX')) and not os.environ.get('NXW_SHIM_OFF'):
    import ctypes, shutil, subprocess
    from pathlib import Path
    _WIN = Path(__file__).resolve().parent.parent
    _XCRUN = str(_WIN / 'xcrun.py')
    _BUILD_APP = str(_WIN / 'build_app.py')

    # Text files written as on a Mac: Python on Windows turns '\n' into '\r\n' in text mode, and the host compares lines of the pipeline's tables as they are
    # (an iPad run refused a shader library because inputs.tsv's "game\t<id>\r" did not match, and took c1_full.tsv as stale). Every text-mode open that names no newline writes '\n'.
    import builtins, io
    _open = io.open
    def _lf_open(file, mode='r', buffering=-1, encoding=None, errors=None, newline=None, closefd=True, opener=None):
        if newline is None and 'b' not in mode and any(c in mode for c in 'wax+'): newline = '\n'
        return _open(file, mode, buffering, encoding, errors, newline, closefd, opener)
    io.open = builtins.open = _lf_open

    # os.replace as on a Mac: Windows refuses to replace a file another thread has open, which POSIX rename allows. The shader build's content-addressed caches
    # (dmsh_mtlcache.py) have threads finish the same entry at once; a replace that keeps failing onto an existing file of the same size is that race, and the copy goes
    import time as _time
    _replace = os.replace
    def _win_replace(src, dst, *a, **k):
        for i in range(20):
            try: return _replace(src, dst, *a, **k)
            except PermissionError:
                if i == 19:
                    try:
                        if os.path.isfile(dst) and os.path.getsize(dst) == os.path.getsize(src): os.remove(src); return None
                    except OSError: pass
                    raise
                _time.sleep(0.05 * (i + 1))
    os.replace = _win_replace

    if os.name == 'nt':
        # POSIX signal names upstream's scripts use (build_ipa_from_nsp.py STOPS, dm/tools/proc_group.py): SIGHUP as the console's close / break signal, the others as numbers
        # for win/proc_group_win.py (SIGKILL ends a process tree, SIGSTOP / SIGCONT suspend and resume it)
        import signal as _sig
        for _n, _v in (('SIGHUP', _sig.SIGBREAK), ('SIGKILL', 9), ('SIGSTOP', 19), ('SIGCONT', 18)):
            if not hasattr(_sig, _n): setattr(_sig, _n, _v)
        # Windows has no fork (multiprocessing's 'fork' context) and no signal.pthread_sigmask. Upstream's forked pools have a serial or threaded mode; make it the default, for this
        # process and every tool it starts: patch_nso.py's in_parallel (x18 scan, spin waits) runs in one process; dmsh_build.py finishes shaders in threads (DMSH_PROCS=0)
        os.environ.setdefault('DM_REWRITE_J', '1')
        os.environ.setdefault('DMSH_PROCS', '0')
    if os.name == 'nt' and not hasattr(os, 'pread'):
        # os.pread (dmsh_build.py's shader package index, pack_ipa.py, romfs.py): ReadFile at an offset (OVERLAPPED). On a synchronous handle that moves the file pointer, which POSIX pread
        # leaves alone, so the position is put back; one lock keeps threads that share a descriptor (dmsh_build.py's threaded shader workers) from seeing the moved pointer
        import msvcrt, threading
        from ctypes import wintypes as _wt
        class _OV(ctypes.Structure):
            _fields_ = [('Internal', ctypes.c_void_p), ('InternalHigh', ctypes.c_void_p), ('Offset', _wt.DWORD), ('OffsetHigh', _wt.DWORD), ('hEvent', _wt.HANDLE)]
        _k32p = ctypes.WinDLL('kernel32', use_last_error=True)
        _k32p.ReadFile.argtypes = [_wt.HANDLE, ctypes.c_void_p, _wt.DWORD, ctypes.POINTER(_wt.DWORD), ctypes.POINTER(_OV)]
        _pread_lock = threading.Lock()
        def _pread(fd, n, offset):
            if n < 0 or offset < 0: raise OSError(22, 'Invalid argument')
            h, buf, got = msvcrt.get_osfhandle(fd), ctypes.create_string_buffer(n), 0
            with _pread_lock:
                cur = os.lseek(fd, 0, os.SEEK_CUR)
                try:
                    while got < n:
                        ov, done = _OV(), _wt.DWORD(0)
                        at = offset + got; ov.Offset, ov.OffsetHigh = at & 0xFFFFFFFF, at >> 32
                        step = min(n - got, 1 << 30)
                        if not _k32p.ReadFile(h, ctypes.addressof(buf) + got, step, ctypes.byref(done), ctypes.byref(ov)):
                            e = ctypes.get_last_error()
                            if e == 38: break   # ERROR_HANDLE_EOF: a short read, as pread at the end of a file
                            raise ctypes.WinError(e)
                        if not done.value: break
                        got += done.value
                finally: os.lseek(fd, cur, os.SEEK_SET)
            return buf.raw[:got]
        os.pread = _pread
    if os.name == 'nt' and 'fcntl' not in sys.modules:
        # fcntl.flock (shader_cache.py, tree_tar.py, regress.py ...): Windows has no fcntl; nxw_fcntl.py does flock on LockFileEx
        sys.path.insert(0, str(Path(__file__).resolve().parent)); import nxw_fcntl; sys.path.pop(0)
        sys.modules['fcntl'] = nxw_fcntl
        # os.open of a folder, read only (tree_tar.py takes its lock on the parent folder): POSIX allows it, Windows' C runtime refuses; a handle opened with
        # FILE_FLAG_BACKUP_SEMANTICS becomes the descriptor. LockFileEx refuses a folder's handle, which tree_tar takes as a drive without flock (no lock, as before it)
        _os_open = os.open
        def _open_dir(path, flags, mode=0o777, *, dir_fd=None):
            try: return _os_open(path, flags, mode, dir_fd=dir_fd) if dir_fd is not None else _os_open(path, flags, mode)
            except PermissionError:
                if dir_fd is not None or flags & (os.O_WRONLY | os.O_RDWR) or not os.path.isdir(path): raise
                import msvcrt
                k = ctypes.WinDLL('kernel32', use_last_error=True)
                k.CreateFileW.restype = ctypes.c_void_p
                k.CreateFileW.argtypes = [ctypes.c_wchar_p, ctypes.c_uint32, ctypes.c_uint32, ctypes.c_void_p, ctypes.c_uint32, ctypes.c_uint32, ctypes.c_void_p]
                h = k.CreateFileW(os.fspath(path), 0x80000000, 7, None, 3, 0x02000000, None)   # GENERIC_READ, share all, OPEN_EXISTING, FILE_FLAG_BACKUP_SEMANTICS
                if h in (None, ctypes.c_void_p(-1).value): raise
                return msvcrt.open_osfhandle(h, os.O_RDONLY)
        os.open = _open_dir

    class _NoLib:
        def __getattr__(self, name): raise AttributeError(f'{name} (no process-wide C library on Windows)')
    class _CCCrypt:
        """CommonCrypto's CCCrypt (uepak.py decrypts Unreal pak indexes with AES-256 ECB through it) on Windows' CNG (bcrypt.dll): AES in ECB mode, decrypt and encrypt, no padding"""
        restype = argtypes = None
        def __call__(self, op, alg, options, key, keylen, iv, data, datalen, out, outlen, moved):
            if alg != 0 or options not in (0, 2): return -4301   # kCCUnimplemented: only AES (0) in ECB mode (2), unpadded
            from ctypes import wintypes, byref, c_void_p, c_ulong, create_unicode_buffer
            bc = ctypes.WinDLL('bcrypt'); h = c_void_p(); hk = c_void_p(); res = c_ulong()
            if bc.BCryptOpenAlgorithmProvider(byref(h), ctypes.c_wchar_p('AES'), None, 0): return -4300
            try:
                mode = create_unicode_buffer('ChainingModeECB')
                bc.BCryptSetProperty(h, ctypes.c_wchar_p('ChainingMode'), mode, ctypes.sizeof(mode), 0)
                k = bytes(key)[:keylen]
                if bc.BCryptGenerateSymmetricKey(h, byref(hk), None, 0, k, len(k), 0): return -4300
                src = bytes(data)[:datalen]
                fn = bc.BCryptDecrypt if op == 1 else bc.BCryptEncrypt
                if fn(hk, src, len(src), None, None, 0, out, outlen, byref(res), 0): return -4300
                moved._obj.value = res.value if hasattr(moved, '_obj') else res.value
                return 0
            finally:
                if hk: bc.BCryptDestroyKey(hk)
                bc.BCryptCloseAlgorithmProvider(h, 0)
    class _LibSystem:
        CCCrypt = _CCCrypt()
    _CDLL = ctypes.CDLL
    def _cdll(name, *a, **k):
        if name is None: return _NoLib()
        if isinstance(name, str) and name.endswith('libSystem.B.dylib'): return _LibSystem()
        return _CDLL(name, *a, **k)
    ctypes.CDLL = _cdll

    _XC = {}
    def _xcrun_direct(rest):
        """xcrun -sdk <sdk> metal / metallib ... straight to the Windows Metal tool, without a Python per call (a shader build makes thousands of them: about 0.1 s each).
        None for anything else, which goes through win/xcrun.py"""
        if len(rest) < 3 or rest[0] not in ('-sdk', '--sdk') or rest[2] not in ('metal', 'metallib'): return None
        if 'mod' not in _XC:
            sys.path.insert(0, str(_WIN)); import xcrun as _x, toolchain as _t; _XC['mod'] = (_x, _t)
        x, t = _XC['mod']; sdk, tool = rest[1], rest[2]
        key = (sdk, tool)
        if key not in _XC: _XC[key] = t.metal_tool(sdk, tool)
        exe = _XC[key]
        if not exe: return None
        return t.cmd(exe) + (x.metal_args(sdk, rest[3:]) if tool == 'metal' else rest[3:])

    # Apple's Metal tools for Windows (metal.exe, metallib.exe, ...) split every path argument at its spaces, quoted or not (`metal -c "D:\My Games\a.metal"`: no such file 'D:\My').
    # 8.3 short names are off on many volumes, so a path with a space is rewritten through a directory junction (no admin rights needed) whose own path has none:
    # <LOCALAPPDATA>\nxw_nospace\<hash of the folder> → the deepest folder whose name has a space, plus the rest of the path. A file name that itself has a space is left as it is.
    import re as _re, threading as _thr, hashlib as _hl
    _JLOCK, _JDONE = _thr.Lock(), {}
    _DRIVE = _re.compile(r'[A-Za-z]:[\\/]')
    def _junction_root():
        for r in (os.environ.get('LOCALAPPDATA'), (os.environ.get('SystemDrive') or 'C:') + '\\'):
            if r and ' ' not in r: return os.path.join(r, 'nxw_nospace')
        return None
    def _nospace(a):
        if not isinstance(a, str) or ' ' not in a or os.name != 'nt': return a
        m = _DRIVE.search(a)
        if not m: return a
        prefix, p = a[:m.start()], a[m.start():]
        parts = _re.split(r'[\\/]', p)
        k = max((i for i, c in enumerate(parts) if ' ' in c), default=-1)
        if k < 0: return a
        base = '\\'.join(parts[:k + 1])
        if not os.path.isdir(base): return a   # a file name with a space, or a folder that does not exist yet
        root = _junction_root()
        if not root: return a
        link = os.path.join(root, _hl.sha1(os.path.normcase(os.path.abspath(base)).encode('utf-8')).hexdigest()[:16])
        with _JLOCK:
            if link not in _JDONE:
                try:
                    import _winapi
                    os.makedirs(root, exist_ok=True)
                    if not os.path.isdir(link): _winapi.CreateJunction(os.path.abspath(base), link)
                    _JDONE[link] = os.path.isdir(link)
                except OSError: _JDONE[link] = False
        if not _JDONE[link]: return a
        return prefix + '\\'.join([link] + parts[k + 1:])
    def _metal_nospace(cmd):
        if not cmd or not isinstance(cmd[0], str): return cmd
        b = cmd[0].replace('\\', '/').rsplit('/', 1)[-1].lower()
        if not (b.startswith('metal') and b.endswith('.exe')): return cmd
        return [cmd[0]] + [_nospace(a) for a in cmd[1:]]

    def _map(args):
        out = _map1(args)
        return _metal_nospace(out) if isinstance(out, list) else out

    def _map1(args):
        if isinstance(args, (str, bytes)) or not args: return args
        args = [os.fspath(a) if isinstance(a, os.PathLike) else a for a in args]
        if not isinstance(args[0], str): return args
        head = args[0].replace('\\', '/'); base = head.rsplit('/', 1)[-1].lower()
        if base in ('xcrun', 'xcrun.exe'): return _xcrun_direct(args[1:]) or [sys.executable, _XCRUN] + args[1:]
        if base == 'nxw_oodle_host': return [sys.executable, str(_WIN / 'oodle_emu.py')] + args[1:]   # the Mac host's decoder tool mode, emulated
        if base == 'dmsh_xlate' and '/dmsh_xlate_bin/' in head: return [shutil.which('dotnet') or 'dotnet', args[0] + '.dll'] + args[1:]
        if base == 'nx_extract' and '/nx_extract_bin/' in head: return [shutil.which('dotnet') or 'dotnet', args[0] + '.dll'] + args[1:]   # the committed nx_extract is a Mach-O too
        if base in ('python3', 'python3.exe'): return [sys.executable] + args[1:]
        if base in ('bash', 'bash.exe') and len(args) > 1 and args[1].replace('\\', '/').endswith('dm/ios/tools/build_ipa.sh'): return [sys.executable, _BUILD_APP] + args[2:]
        if base == 'which' and len(args) == 2: return [sys.executable, '-c', 'import shutil,sys; p=shutil.which(sys.argv[1]); print(p or ""); sys.exit(0 if p else 1)', args[1]]
        return args

    # NXW_AUTO_SDK_CUTS (a JSON file the Windows driver writes, win/sdk_auto_cuts.py): {sdk build ID: [[offset, old, new, reason], ...]} for sdk builds dm/tools/sdk_patches.py does not
    # register. patch_nso.py loads sdk_patches.py by its path (importlib.util.spec_from_file_location); its CUTS gain these entries, never replacing a registered build's
    # NXW_MOD_CUTS (win/mods.py through the driver): {"extend": {build ID: cuts}, "new": {build ID: cuts}}: a mod's code patches join the cuts of the patch file that registers the
    # build (extend), or sdk_patches.py's table when none does (new), so patch_nso.py's one-claim-per-build rule holds
    if os.environ.get('NXW_AUTO_SDK_CUTS') or os.environ.get('NXW_MOD_CUTS'):
        import importlib.util, json
        _sffl = importlib.util.spec_from_file_location
        def _json(var):
            try: return json.loads(Path(os.environ[var]).read_text(encoding='utf-8')) if os.environ.get(var) else {}
            except (OSError, ValueError): return {}
        def _spec_from_file_location(name, location=None, *a, **k):
            spec = _sffl(name, location, *a, **k)
            loc = os.fspath(location).replace(chr(92), '/') if location else ''
            if spec and name.startswith('patches_') and (loc.endswith('dm/tools/sdk_patches.py') or loc.endswith('/patches.py')):
                load = spec.loader.exec_module
                def exec_module(m):
                    load(m)
                    if not hasattr(m, 'CUTS'): m.CUTS = {}
                    mods = _json('NXW_MOD_CUTS')
                    if loc.endswith('dm/tools/sdk_patches.py'):
                        for bid, cuts in _json('NXW_AUTO_SDK_CUTS').items(): m.CUTS.setdefault(bid, [tuple(c) for c in cuts])
                        for bid, cuts in mods.get('new', {}).items(): m.CUTS.setdefault(bid, [tuple(c) for c in cuts])
                    for bid, cuts in mods.get('extend', {}).items():
                        if bid in m.CUTS: m.CUTS[bid] = list(m.CUTS[bid]) + [tuple(c) for c in cuts]
                spec.loader.exec_module = exec_module
            return spec
        importlib.util.spec_from_file_location = _spec_from_file_location

    # The Mac shader libraries (xcrun -sdk macosx metal / metallib … -o <file>): the iOS build never packs them, and what it reads from the Mac outputs (c1_guard.py, cb_extent.py)
    # is the MSL and the JSON beside them. An empty file is written in place of each, with no process at all (starting one costs about 0.35 s here, as much as the compile),
    # which halves the shader stage. NXW_MAC_METAL=1 compiles them for real
    _run = subprocess.run
    def _run_fast(args, *a, **k):
        if (not os.environ.get('NXW_MAC_METAL') and isinstance(args, (list, tuple)) and len(args) > 4 and isinstance(args[0], str)
                and args[0].replace('\\', '/').rsplit('/', 1)[-1].lower() in ('xcrun', 'xcrun.exe') and args[1] in ('-sdk', '--sdk') and str(args[2]).startswith('macosx')
                and args[3] in ('metal', 'metallib') and '-o' in args):
            out = os.fspath(args[list(args).index('-o') + 1])
            with _open(out, 'wb'): pass
            return subprocess.CompletedProcess(args, 0, b'' if not k.get('text') else '', b'' if not k.get('text') else '')
        return _run(args, *a, **k)
    subprocess.run = _run_fast

    _init = subprocess.Popen.__init__
    def _popen_init(self, args, *a, **k):
        if os.environ.get('NXW_SHIM_TRACE'): print('nxw shim:', args, '->', _map(args), file=sys.stderr)
        _init(self, _map(args), *a, **k)
    subprocess.Popen.__init__ = _popen_init
