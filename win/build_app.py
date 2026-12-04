#!/usr/bin/env python3
# Windows replacement for dm/ios/tools/build_ipa.sh: the same unsigned all-in-one IPA (rewritten modules compiled into the executable, iOS shader libraries at DmIOS.app/msl,
# add-on content at DmIOS.app/aoc, the RomFS at DmIOS.app/romfs or romfs.img), built without Xcode:
#   xcodegen + xcodebuild   → LLVM clang (-target arm64-apple-ios26.0 -isysroot <iPhoneOS SDK>) per source file, linked by ld64.lld
#   the Swift sources       → Objective-C stand-ins in win/ios (Launcher.m for Launcher*.swift, GameMenu.m for GameMenu.swift, PrewarmUpload.m), so no Swift toolchain is needed
#   actool (asset catalog)  → loose PNG icons named in CFBundleIcons (Pillow scales the game's icon.jpg)
#   sips / plutil           → Pillow / plistlib
#   gen_build.py (make -n)  → dm/host/Makefile read in host_sources(): the host's SRC / GFX lists and the libvpx, dav1d and opus sources, with the same header paths and defines
#                             (checked against the Makefile text, so an upstream change that this reading cannot follow stops the build with a clear message)
# Inputs: the same environment as build_ipa.sh (GAME, W, PATCHED, ROMFS, MSL_IOS, AOC, GFXAPI, CONTROL, DM_DISPLAY_NAME, DM_APP_VERSION, DM_BUNDLE_ID, DM_SHOW_FPS, DM_LANG, DM_ENV_FILE,
# DM_ICON, STD_FONT, DM_COPY_ROMFS, DM_SHADER_FILES, IOS_PULL, DM_PSO_GPUS, DM_METAL_CAPTURE) plus the Windows driver's NXW_* (split builds, mods, capture IPAs, entitlements).
# A game of several programs (PROGRAMS_TSV) is not built here yet: it stops with a message.
# Usage: win/build_app.py [output.ipa]   (--prepare-xcode is a Mac-only mode)
# It never signs for a device: the sideloading tool (Sideloadly, AltStore, ...) signs the IPA, as with the upstream build.
import concurrent.futures as cf, hashlib, json, os, plistlib, re, shutil, subprocess, sys, time
from pathlib import Path
WIN = Path(__file__).resolve().parent
sys.path.insert(0, str(WIN))
import toolchain as tc

REPO = tc.REPO
DM = REPO / 'dm'
IOS = DM / 'ios'
HOST = DM / 'host'
sys.path.insert(0, str(DM / 'tools'))
import romfs as rfs   # the RomFS as a folder or as one DMROMFS1 image (nx_extract --romfs-image), read alike
import shader_lib     # an NVN game's shader libraries as the folder b-<chain>/ or the one file b-<chain>.img

CPU = 'apple-m1'   # project.yml OTHER_CFLAGS: the oldest chip the app supports; not newer (an A18 target's I8MM stopped an M1 iPad with SIGILL in dav1d)
SWIFT_STANDINS = ['Launcher.m', 'GameMenu.m', 'PrewarmUpload.m']   # win/ios: what the Swift sources of dm/ios/Sources provide to the Objective-C side
WIN_IOS_EXTRA = ['DataHelp.m', 'nxw_unzip.c']                         # win/ios: the split build's data import


def t(msg): print(f'[{time.strftime("%H:%M:%S")}] {msg}', flush=True)
def die(msg): t(f'FAIL: {msg}'); sys.exit(1)


def py(*args, env=None, capture=True):
    r = subprocess.run([sys.executable, *map(str, args)], capture_output=capture, text=True, env=env)
    if r.returncode: die(f'{Path(str(args[0])).name} {" ".join(map(str, args[1:]))}: {(r.stderr or r.stdout or "").strip()[-2000:]}')
    return (r.stdout or '').strip() if capture else ''


# ---- dm/host/Makefile, read ----
def _mk_var(mk, name):
    """The value of a Makefile variable assignment NAME=... (continuation lines joined)"""
    m = re.search(rf'^{name}\s*[:]?=(.*(?:\\\n.*)*)', mk, re.M)
    if not m: die(f'dm/host/Makefile has no {name}= line: update host_sources() in win/build_app.py')
    return m.group(1).replace('\\\n', ' ').strip()


def _mk_expect(mk, line):
    if line not in mk: die(f'dm/host/Makefile changed (expected: {line[:120]}…): update host_sources() in win/build_app.py')


def _sorted(paths): return sorted(paths, key=lambda p: os.path.relpath(p, HOST).replace('\\', '/'))   # make's $(sort) orders the words as text


def host_sources(game_h_dir, msl_h_dir):
    """(sources, include dirs, defines) as gen_build.py takes them from `make -n -B dmhost`: the host's SRC and GFX, then the libvpx, dav1d and opus sources; header paths in the
    order of their compile lines (the host's first), then the folder of every source; the defines of every line (opus's)"""
    mk = (HOST / 'Makefile').read_text(encoding='utf-8')
    # SRC: literal file names and one $(sort $(wildcard hle_*.c)); anything else is new and needs reading here
    src_words = _mk_var(mk, 'SRC')
    wild = re.compile(r'\$\(sort \$\(wildcard ([^)]+)\)\)')
    rest = wild.sub('', src_words)
    if '$' in rest: die(f'dm/host/Makefile SRC= has a construct win/build_app.py does not read: {rest}')
    src = []
    for part in re.split(r'(\$\(sort \$\(wildcard [^)]+\)\))', src_words):
        m = wild.fullmatch(part.strip())
        if m:
            for pat in m.group(1).split(): src += sorted(HOST.glob(pat), key=lambda p: p.name)
        else: src += [HOST / w for w in part.split()]
    missing = [p.name for p in src if not p.exists()]
    if missing: die(f'dm/host/Makefile SRC names files that do not exist: {" ".join(missing)}')
    # GFX: one $(sort $(wildcard ...)) over dm/gfx folders
    gfx_words = _mk_var(mk, 'GFX')
    m = re.fullmatch(r'\$\(sort \$\(wildcard ([^)]+)\)\)', gfx_words) or die(f'dm/host/Makefile GFX= changed: {gfx_words}')
    gfx = []
    for pat in m.group(1).split():
        d, g = pat.rsplit('/', 1)
        gfx += list((HOST / d).glob(g))
    gfx = _sorted(gfx)
    # The libraries (their compile rules: -I and -D)
    _mk_expect(mk, "VPX_SRC=$(sort $(shell find $(VPX) -name '*.c'))")
    _mk_expect(mk, "DAV1D_SRC=$(sort $(filter-out %_tmpl.c,$(wildcard $(DAV1D)/src/*.c)) $(DAV1D)/src/arm/cpu.c $(wildcard $(DAV1D)/config/tmpl/*.c) \\\n"
                   "          $(filter-out %_tmpl.S %/util.S,$(wildcard $(DAV1D)/src/arm/64/*.S)))")
    _mk_expect(mk, "OPUS_SRC=$(sort $(shell find $(OPUS) -name '*.c'))")
    vpx, dav1d, opus = DM / 'third_party/libvpx', DM / 'third_party/dav1d', DM / 'third_party/opus'
    vpx_src = sorted(vpx.rglob('*.c'), key=lambda p: p.as_posix())
    dav1d_src = sorted([p for p in (dav1d / 'src').glob('*.c') if not p.name.endswith('_tmpl.c')] + [dav1d / 'src/arm/cpu.c'] + list((dav1d / 'config/tmpl').glob('*.c'))
                       + [p for p in (dav1d / 'src/arm/64').glob('*.S') if not p.name.endswith('_tmpl.S') and p.name != 'util.S'], key=lambda p: p.as_posix())
    opus_src = sorted(opus.rglob('*.c'), key=lambda p: p.as_posix())
    opus_defs = _mk_var(mk, 'OPUS_DEFS').split()
    # Header paths: HOST_CFLAGS's -I in order, then each library's rule
    _mk_expect(mk, 'HOST_CFLAGS = $(CFLAGS) -I../gfx/nvn/include -I$(dir $(MSL_H)) -I../third_party/vulkan-headers/include -I$(dir $(GAME_H)) -I$(VPX) -I$(DAV1D)/include -I$(OPUS)/include -I../third_party/stb_vorbis -fobjc-arc')
    incs = [DM / 'gfx/nvn/include', msl_h_dir, DM / 'third_party/vulkan-headers/include', game_h_dir, vpx, dav1d / 'include', opus / 'include', DM / 'third_party/stb_vorbis',
            vpx / 'config', dav1d, dav1d / 'config', opus, opus / 'celt', opus / 'silk', opus / 'src']   # the libraries' rules: -I$(VPX) -I$(VPX)/config, -I$(DAV1D) ..., -I$(OPUS) ...
    for rule in ('-I$(VPX) -I$(VPX)/config -c', '-I$(DAV1D) -I$(DAV1D)/include -I$(DAV1D)/config -c', '$(OPUS_DEFS) -I$(OPUS) -I$(OPUS)/include -I$(OPUS)/celt -I$(OPUS)/silk -I$(OPUS)/src -c'):
        _mk_expect(mk, rule)
    files = []
    for s in src + gfx + vpx_src + dav1d_src + opus_src:
        s = s.resolve()
        if s.stem.endswith('_mac'): continue   # Mac-only sources (front_mac.m, audio_input_mac.m, ...): gen_build.py's _mac rule
        if s.parent == (IOS / 'Sources').resolve(): continue   # iOS sources the host borrows are compiled once, as iOS sources
        files.append(s)
    dirs = []
    for s in files:
        if s.parent not in dirs: dirs.append(s.parent)
    incs = [Path(i).resolve() for i in incs]
    return files, incs + [d for d in dirs if d not in incs], opus_defs


def host_frameworks(sdk):
    """HOST_FRAMEWORKS of dm/host/Makefile, those the iOS SDK has (gen_build.py), then what the UIKit side uses (project.yml's Photos dependency; UIKit through module autolinking)"""
    mk = (HOST / 'Makefile').read_text(encoding='utf-8')
    fws = re.findall(r'-framework (\w+)', _mk_var(mk, 'HOST_FRAMEWORKS'))
    fw_dir = sdk / 'System/Library/Frameworks'
    out = [f for f in dict.fromkeys(fws + ['Photos', 'UIKit', 'Foundation', 'CoreGraphics']) if (fw_dir / f'{f}.framework').is_dir()]
    left = [f for f in fws if f not in out]
    if left: t(f'frameworks not in the iOS SDK, left out of the link: {" ".join(left)}')
    return out


IMPORT = re.compile(r'^\s*#\s*(?:import|include)\s*<(\w+)/', re.M)


def frameworks(sdk, files):
    fw_dir = sdk / 'System/Library/Frameworks'
    out = host_frameworks(sdk)
    for f in files:
        if f.suffix not in ('.m', '.c', '.h'): continue
        for name in IMPORT.findall(f.read_text(encoding='utf-8', errors='replace')):
            if name not in out and (fw_dir / f'{name}.framework').is_dir(): out.append(name)
    return out


def app_sources():
    """The app's own sources: dm/ios/Sources (Objective-C; the Swift files are replaced by win/ios stand-ins) and win/ios"""
    files = [p.resolve() for p in sorted((IOS / 'Sources').glob('*.m'))]
    swift = sorted(p.name for p in (IOS / 'Sources').glob('*.swift'))
    known = {'DmHostingController.swift', 'GameMenu.swift', 'Launcher.swift', 'LauncherRow.swift', 'LauncherSettings.swift', 'LauncherUsers.swift', 'PrewarmUpload.swift', 'SaveSyncReport.swift'}
    new = [s for s in swift if s not in known]
    if new: t(f'[RED] Swift sources this build has no stand-in for (their features are missing from the app): {" ".join(new)}')
    return files + [(WIN / 'ios' / n).resolve() for n in SWIFT_STANDINS + WIN_IOS_EXTRA]


def host_msl(gen):
    """The host's own Metal shaders compiled for iOS into <gen>/msl-iphoneos/host_msl_gen.h (the Makefile's host_msl rule with MSL_SDK=iphoneos, MSL_MIN_iphoneos)"""
    mk = (HOST / 'Makefile').read_text(encoding='utf-8')
    m = re.search(r'^MSL_MIN_iphoneos = (\S+)', mk, re.M) or die('dm/host/Makefile has no MSL_MIN_iphoneos')
    out = gen / 'msl-iphoneos' / 'host_msl_gen.h'; out.parent.mkdir(parents=True, exist_ok=True)
    srcs = sorted((DM / 'gfx/msl').glob('*.metal'), key=lambda p: p.name)
    py(DM / 'gfx/tools/host_msl.py', '--sdk', 'iphoneos', '--min', m.group(1), out, *srcs)
    return out.parent


# ---- compile + link ----
def compile_all(clang, sdk, files, incs, defs, obj_dir, extra_defs):
    target = f'arm64-apple-ios{tc.setting("ios_deployment", tc.IOS_DEPLOYMENT)}'
    common = ['-target', target, '-isysroot', str(sdk), '-Os', f'-mcpu={CPU}', '-w', '-fno-common', '-DNS_BLOCK_ASSERTIONS=1', *defs, *extra_defs] + [f'-I{i}' for i in incs]
    obj_dir.mkdir(parents=True, exist_ok=True)
    jobs, objs = [], []
    for f in files:
        if f == (HOST / 'main.c').resolve(): flags = common + ['-std=gnu11', '-Dmain=dm_main']   # the host's main, started by main.m (project.yml compilerFlags)
        elif f.suffix == '.c': flags = common + ['-std=gnu11']
        elif f.suffix == '.m': flags = common + ['-std=gnu11', '-fobjc-arc', '-fmodules']
        elif f.suffix == '.S': flags = common
        else: continue
        key = hashlib.sha256((str(f) + '\0' + '\0'.join(flags)).encode()).hexdigest()[:12]
        o = obj_dir / f'{f.stem}-{key}.o'
        objs.append(o)
        if o.exists() and o.stat().st_mtime >= f.stat().st_mtime and not dep_newer(o): continue
        jobs.append((f, o, flags))
    t(f'compile: {len(jobs)} of {len(objs)} files (clang {target}, -mcpu={CPU})')
    def one(j):
        f, o, flags = j
        d = o.with_suffix('.d')
        r = subprocess.run([str(clang), *flags, '-MMD', '-MF', str(d), '-c', str(f), '-o', str(o) + '.tmp'], capture_output=True, text=True)
        if r.returncode == 0: os.replace(str(o) + '.tmp', o)
        return f, r
    bad = []
    with cf.ThreadPoolExecutor(max_workers=os.cpu_count() or 4) as ex:
        for i, (f, r) in enumerate(ex.map(one, jobs), 1):
            if r.returncode: bad.append((f, r.stderr))
            if i % 100 == 0 or i == len(jobs): t(f'compile: {i}/{len(jobs)}')
    if bad:
        for f, err in bad[:8]: print(f'---- {f}\n' + '\n'.join(l for l in err.splitlines() if 'error' in l)[:3000], file=sys.stderr)
        die(f'{len(bad)} file(s) did not compile')
    return objs


def dep_newer(o):
    """True when a header the object was built from (its .d file) is newer than the object"""
    d = o.with_suffix('.d')
    if not d.exists(): return True
    mt = o.stat().st_mtime
    text = d.read_text(errors='replace').replace('\\\n', ' ')
    for dep in re.split(r'(?<!\\)\s+', text.split(':', 1)[-1]):
        dep = dep.replace('\\ ', ' ').strip()
        if dep and os.path.exists(dep) and os.path.getmtime(dep) > mt: return True
    return False


def link(clang, sdk, objs, fws, embed_flags, out):
    target = f'arm64-apple-ios{tc.setting("ios_deployment", tc.IOS_DEPLOYMENT)}'
    args = [str(clang), '-target', target, '-isysroot', str(sdk), '-fuse-ld=lld', '-fobjc-arc', *(['-Wl,-adhoc_codesign'] if os.environ.get('NXW_ENTITLEMENTS', '1') != '0' else []), '-o', str(out), *map(str, objs),
            '-Wl,-rpath,@executable_path/Frameworks', '-lobjc', '-lz', '-lc++', *[x for f in fws for x in ('-framework', f)], *embed_flags]
    rt = compat_rt_needed(clang)
    if rt: args.append(str(rt))
    t(f'link: {len(objs)} objects, {len(fws)} frameworks (ld64.lld)')
    rsp = Path(str(out) + '.rsp')   # a response file: the object list passes Windows' 32 K command-line limit (WinError 206)
    rsp.write_text('\n'.join('"' + a.replace('\\', '/') + '"' for a in args[1:]) + '\n', encoding='utf-8')
    r = subprocess.run([args[0], f'@{rsp}'], capture_output=True, text=True)
    if r.returncode: print(r.stderr[-6000:], file=sys.stderr); die('link failed')


def compat_rt_needed(clang):
    """LLVM for Windows ships no Darwin compiler-rt (libclang_rt.ios.a), which provides __isPlatformVersionAtLeast for @available; win/ios/compat_rt.c stands in for it"""
    r = subprocess.run([str(clang), '-print-resource-dir'], capture_output=True, text=True)
    res = Path(r.stdout.strip()) if r.returncode == 0 else None
    if res and list(res.glob('lib/darwin/libclang_rt.ios.a')): return None
    return WIN / 'build' / 'compat_rt.o'


def build_compat_rt(clang, sdk):
    rt = compat_rt_needed(clang)
    if rt:
        rt.parent.mkdir(parents=True, exist_ok=True)
        r = subprocess.run([str(clang), '-target', f'arm64-apple-ios{tc.IOS_DEPLOYMENT}', '-isysroot', str(sdk), '-Os', '-c', str(WIN / 'ios/compat_rt.c'), '-o', str(rt)], capture_output=True, text=True)
        if r.returncode: print(r.stderr, file=sys.stderr); die('compat_rt.c')


# ---- bundle ----
def info_plist(bundle_id, name, version, category, show_fps, lang, sdk_ver, sdk_build, icons):
    p = {
        'CFBundleDevelopmentRegion': 'en', 'CFBundleExecutable': 'DmIOS', 'CFBundleIdentifier': bundle_id, 'CFBundleInfoDictionaryVersion': '6.0',
        'CFBundleName': 'DmIOS', 'CFBundleDisplayName': name, 'CFBundlePackageType': 'APPL', 'CFBundleShortVersionString': version, 'CFBundleVersion': version,
        'CFBundleSupportedPlatforms': ['iPhoneOS'], 'DTPlatformName': 'iphoneos', 'DTPlatformVersion': sdk_ver, 'DTSDKName': f'iphoneos{sdk_ver}', 'DTSDKBuild': sdk_build,
        'MinimumOSVersion': tc.setting('ios_deployment', tc.IOS_DEPLOYMENT), 'LSRequiresIPhoneOS': True, 'UIDeviceFamily': [1, 2], 'UIRequiredDeviceCapabilities': ['arm64'],
        # dm/ios/project.yml info.properties
        'UILaunchScreen': {}, 'UIFileSharingEnabled': True, 'LSSupportsOpeningDocumentsInPlace': True,
        'UISupportedInterfaceOrientations': ['UIInterfaceOrientationLandscapeRight', 'UIInterfaceOrientationLandscapeLeft'],
        'UISupportedInterfaceOrientations~ipad': ['UIInterfaceOrientationPortrait', 'UIInterfaceOrientationPortraitUpsideDown', 'UIInterfaceOrientationLandscapeRight', 'UIInterfaceOrientationLandscapeLeft'],
        'UIStatusBarHidden': True, 'UIViewControllerBasedStatusBarAppearance': False, 'LSApplicationCategoryType': category,
        'DMShowFPS': show_fps, 'DMLanguage': lang, 'LSSupportsGameMode': True, 'GCSupportsControllerUserInteraction': True,
        'NSBluetoothAlwaysUsageDescription': 'Plays Nintendo Switch 2 controllers over Bluetooth while you hold Sync on one.',
        'NSLocalNetworkUsageDescription': 'Finds other players on this Wi-Fi for local play.', 'NSBonjourServices': ['_http._tcp'],
        'NSPhotoLibraryAddUsageDescription': 'Saves the screenshots you take in the game to your photo library.',
        'GCSupportedGameControllers': [{'ProfileName': 'ExtendedGamepad'}], 'CADisableMinimumFrameDurationOnPhone': True,
        'UIApplicationSceneManifest': {'UIApplicationSupportsMultipleScenes': False, 'UISceneConfigurations': {
            'UIWindowSceneSessionRoleApplication': [{'UISceneConfigurationName': 'Default', 'UISceneDelegateClassName': 'SceneDelegate'}],
            'UIWindowSceneSessionRoleExternalDisplayNonInteractive': [{'UISceneConfigurationName': 'TV', 'UISceneDelegateClassName': 'DmTVSceneDelegate'}]}},
    }
    # The data ZIP import (win/ios/DataHelp.m) runs as a continued-processing task on iOS 26 and later: it goes on in the background with a Live Activity. Its identifiers are
    # <bundle ID>.import.<n> (a signer that changes the bundle ID makes the request fail, and the import runs in the foreground instead)
    p['BGTaskSchedulerPermittedIdentifiers'] = [f'{bundle_id}.import.*']
    p['UIBackgroundModes'] = ['processing']
    if icons:
        p['CFBundleIcons'] = {'CFBundlePrimaryIcon': {'CFBundleIconFiles': ['AppIcon60x60'], 'CFBundleIconName': 'AppIcon'}}
        p['CFBundleIcons~ipad'] = {'CFBundlePrimaryIcon': {'CFBundleIconFiles': ['AppIcon60x60', 'AppIcon76x76', 'AppIcon83.5x83.5'], 'CFBundleIconName': 'AppIcon'}}
    return p


ICONS = [('AppIcon60x60@2x.png', 120), ('AppIcon60x60@3x.png', 180), ('AppIcon76x76@2x~ipad.png', 152), ('AppIcon83.5x83.5@2x~ipad.png', 167), ('AppIcon.png', 1024)]


def make_icons(src, app):
    try: from PIL import Image
    except ImportError: t('no app icon: Pillow is not installed (pip install pillow); the home-screen icon stays blank'); return False
    try: im = Image.open(src).convert('RGB')
    except Exception as e: die(f'the icon {src} is not an image Pillow can read ({e}): give a JPEG or PNG')
    for name, px in ICONS: im.resize((px, px), Image.LANCZOS).save(app / name, 'PNG')
    t(f'app icon: {src}')
    return True


_LISTED = {}
def list_files(src):
    """[(path, path relative to src with '/', size)] of a folder (or one file), by os.scandir (on Windows the sizes come with the listing, no stat per file: TotK's RomFS is
    300,000 files). Listed once per build"""
    src = Path(src)
    if src in _LISTED: return _LISTED[src]
    if src.is_file(): out = [(str(src), '', src.stat().st_size)]
    else:
        out, stack = [], [(str(src), '')]
        while stack:
            d, rel = stack.pop()
            with os.scandir(d) as it:
                for e in it:
                    r = rel + e.name
                    if e.is_dir(follow_symlinks=False): stack.append((e.path, r + '/'))
                    else: out.append((e.path, r, e.stat(follow_symlinks=False).st_size))
    out.sort(key=lambda x: x[1]); _LISTED[src] = out
    return out


def split_data(data, parts, stamp, name, skip_suffix=()):
    """Fill the data folder of a split build: {path inside it: source folder or file}. Files are hard-linked (no disk space) on several threads, and copied where links fail
    (another drive). A folder that a build with the same stamp and the same files filled is kept as it is; otherwise it is made again in <folder>.partial and swapped in,
    so it never mixes files from two builds. Returns (files, bytes)"""
    todo = [(f, f'{rel}/{r}' if r else rel, n) for rel, src in parts.items() for f, r, n in list_files(src) if not r.endswith(tuple(skip_suffix)) or not r]
    count, size = len(todo), sum(n for _, _, n in todo)
    sig = stamp + f'files\t{count}\nbytes\t{size}\n'
    if (data / 'nxw_data.tsv').is_file() and (data / 'nxw_data.tsv').read_text(encoding='utf-8') == sig:
        t(f'split build: reusing the data folder {data} ({count:,} files, {size / 2**30:.2f} GB, the same build)')
        return count, size
    t(f'split build: game files and shader libraries go to {data} ({count:,} files, hard links on {min(32, (os.cpu_count() or 4) * 2)} threads)')
    tmp = data.with_name(data.name + '.partial')
    if tmp.exists(): shutil.rmtree(tmp)
    for d in sorted({str(Path(r).parent) for _, r, _ in todo}): (tmp / d).mkdir(parents=True, exist_ok=True)
    def one(item):
        f, r, _ = item; dst = tmp / r
        try: os.link(f, dst)
        except OSError: shutil.copy2(f, dst)
    with cf.ThreadPoolExecutor(min(32, (os.cpu_count() or 4) * 2)) as ex: list(ex.map(one, todo, chunksize=256))
    (tmp / 'nxw_data.tsv').write_text(sig, encoding='utf-8')
    (tmp / 'README.txt').write_text(
        f'{name}: game data for the split IPA\n\n'
        'Install the IPA, open it once, then copy this whole folder (or its contents) into the app\'s Documents:\n'
        '  - Windows: Apple Devices app (or iTunes) > your iPhone/iPad > Files > the app > drag this folder in\n'
        '  - iPhone/iPad: Files app > On My iPhone/iPad > the app (from a USB drive, a network share or iCloud Drive)\n'
        'Then fully close and reopen the app. Re-signing the IPA later does not touch these files.\n'
        'Copy the data folder again only after a new build of the same game (nxw_data.tsv names the build).\n', encoding='utf-8')
    if data.exists(): shutil.rmtree(data)
    os.replace(tmp, data)
    t(f'data folder: {count:,} files, {size / 2**30:.2f} GB')
    return count, size


def git_commit():
    """DMCommit (build_ipa.sh): the checkout's commit, +dirty with uncommitted changes to tracked files; None without git"""
    git = shutil.which('git')
    if not git: return None
    r = subprocess.run([git, '-C', str(DM), 'rev-parse', '--short=12', 'HEAD'], capture_output=True, text=True)
    if r.returncode: return None
    s = subprocess.run([git, '-C', str(DM), 'status', '--porcelain', '--untracked-files=no'], capture_output=True, text=True)
    return r.stdout.strip() + ('+dirty' if s.stdout.strip() else '')


def main():
    if len(sys.argv) > 1 and sys.argv[1] == '--prepare-xcode': die('--prepare-xcode makes an Xcode project: it needs a Mac (this Windows build packs the IPA directly)')
    env = os.environ
    if env.get('PROGRAMS_TSV'): die('a game of several programs (PROGRAMS_TSV: Super Mario 3D All-Stars) is not built on Windows yet')
    if env.get('DM_IOS_VARIANT'): die('DM_IOS_VARIANT (an embedded code variant) is not built on Windows yet')
    game = env.get('GAME') or die('GAME is not set')
    w = Path(env.get('W') or die('W is not set: W=<NSP folder>/<title ID>-work'))
    sys.path.insert(0, str(DM / 'games')); import game as gm
    prof = gm.load(game)
    gd = Path(py(DM / 'games/game.py', 'dir', game))
    gp = lambda k: prof.get(k)
    if not (gd / 'game.tsv').exists(): die(f'no game profile {gd}/game.tsv')
    pkg = gp('package')
    patched = Path(env.get('PATCHED') or w / f'build/patched_{pkg}')
    romfs = rfs.Path(env.get('ROMFS') or rfs.source(w / f'data/{pkg}'))   # <extraction>/RomFS.img, else the RomFS folder (build_ipa.sh)
    image = rfs.is_image(romfs)
    msl_ios = Path(env.get('MSL_IOS') or w / 'build/ios/dmsh_b')
    aoc = Path(env['AOC']) if env.get('AOC') else (None if 'AOC' in env else w / 'data/aoc')
    out_ipa = Path(sys.argv[1]) if len(sys.argv) > 1 else w.parent / gp('ipa')
    marker = gp('romfs_marker')
    if not (patched / 'main.fixups.tsv').exists(): die(f'no rewritten main in {patched} (run dm/tools/patch_nso.py first)')
    mods = py(DM / 'games/game.py', 'modules', game, patched).split()   # main's build row, as the host picks them
    nacp = w / 'data/v0/control.nacp'
    if not nacp.exists(): nacp = romfs.parent / 'control.nacp'
    vnacp = romfs.parent / 'control.nacp'
    if not vnacp.exists(): vnacp = w / 'data/v0/control.nacp'
    name = env.get('DM_DISPLAY_NAME') or py(DM / 'tools/nacp.py', nacp)
    r = subprocess.run([sys.executable, str(DM / 'tools/nacp.py'), '--version', str(vnacp)], capture_output=True, text=True)
    version = env.get('DM_APP_VERSION') or (r.stdout.strip() if r.returncode == 0 and r.stdout.strip() else '1.0')
    vnacp = Path(env['CONTROL']) if env.get('CONTROL') else vnacp   # from here on, the file that lists the game's languages for the launcher's settings
    bundle_id = env.get('DM_BUNDLE_ID') or f'org.nxnativewindows.{game.lower()}'
    prefix = env.get('NXW_BUNDLE_PREFIX')   # the Windows driver's default prefix (org.nxnativewindows), unless --bundle-id named an ID
    if prefix and bundle_id.startswith('org.nxnative.'): bundle_id = prefix.rstrip('.') + bundle_id[len('org.nxnative'):]
    show_fps = env.get('DM_SHOW_FPS', '0') in ('1', 'YES')
    lang = env.get('DM_LANG') or 'en-US'

    for m in mods:
        if not ((patched / f'{m}.patched.bin').exists() and (patched / f'{m}.fixups.tsv').exists()): die(f'no rewritten module {patched}/{m} (run dm/tools/patch_nso.py first)')
    r = subprocess.run([sys.executable, str(DM / 'tools/romfs.py'), str(romfs), marker], capture_output=True, text=True)
    if r.returncode: die(f'no RomFS at {romfs} (missing {marker})')
    if image and env.get('NXW_MODS_ROMFS'): die('mods\' RomFS folders are laid over a RomFS folder, and this extraction is one RomFS image (RomFS.img)')
    if image and env.get('NXW_SPLIT_DATA', '') not in ('', '0'): die('a split build copies the RomFS as a folder, and this extraction is one RomFS image (RomFS.img): build without --split-data')
    if env.get('NXW_MODS_ROMFS'):   # mods' RomFS folders (win/mods.py): hard links of the game's files with the mods' laid over them
        import mods as nxw_mods
        romfs = nxw_mods.overlay_romfs(romfs, env['NXW_MODS_ROMFS'].split(os.pathsep), w / 'build/romfs_mods', log=t)
    hdr = (DM / 'gfx/nvn/dmsh_chain.h').read_text(encoding='utf-8')
    v = (re.search(r'^#define DMSH_CHAIN "(.*)"', hdr, re.M) or die('no DMSH_CHAIN in dmsh_chain.h')).group(1)
    has_lib = lambda p: subprocess.run([sys.executable, str(DM / 'tools/shader_lib.py'), 'has', str(p)], capture_output=True).returncode == 0
    gfx = env.get('GFXAPI') or ('nvn' if has_lib(msl_ios / f'b-{v}') else 'vulkan' if (msl_ios / 'vk/vk_shaders.metallib').exists()
                                else 'gl' if (msl_ios / 'gl/gl_shaders.metallib').exists() else 'nvn')
    capture = env.get('NXW_CAPTURE_IPA') == '1'   # a capture IPA: no shader libraries (the game runs only to compile its run-time shaders, which its env.txt has the host save)
    if capture:
        msldir = {'vulkan': 'vk', 'gl': 'gl'}.get(gfx, f'b-{v}'); msl_ios = w / 'build/ios/empty_msl'; (msl_ios / msldir).mkdir(parents=True, exist_ok=True)
        t('capture IPA: no shader libraries; the game saves the shaders it compiles at run time into Documents')
    elif gfx == 'vulkan':
        if not (msl_ios / 'vk/vk_shaders.metallib').exists(): die(f'no iOS Vulkan shader library {msl_ios}/vk')
        msldir = 'vk'
    elif gfx == 'gl':
        if not (msl_ios / 'gl/gl_shaders.metallib').exists(): die(f'no iOS GL shader library {msl_ios}/gl')
        msldir = 'gl'
    else:
        msldir = f'b-{v}'
        if not has_lib(msl_ios / msldir): die(f'no iOS shader libraries {msl_ios}/{msldir}')
        inputs = py(DM / 'gfx/tools/dmsh_chain.py', '--inputs', env=dict(env, DM_GAME=game))
        stamp = subprocess.run([sys.executable, str(DM / 'tools/shader_lib.py'), 'cat', str(msl_ios / msldir), 'inputs.tsv'], capture_output=True, text=True).stdout
        lines = stamp.splitlines()
        if f'game\t{game}' not in lines or f'inputs\t{inputs}' not in lines: die(f'the iOS shader libraries {msl_ios}/{msldir} are not a full build from this profile\'s current tables (inputs {inputs})')
        c1 = gd / 'c1_full.tsv'
        first = c1.read_text(encoding='utf-8').splitlines()[:1] if c1.exists() else []
        if not (first and re.match(rf'^# chain b-{re.escape(v)} inputs {re.escape(inputs)}( |$)', first[0])):
            die(f'{c1} is missing or not made from these libraries (chain {v}, inputs {inputs})')
    if gfx == 'nvn' and not capture and (gd / 'gl_capture.tsv').is_file() and (gd / 'gl_capture.tsv').stat().st_size:
        if not ((msl_ios / 'gl/gl_shaders.metallib').exists() and (msl_ios / 'gl/gl_shaders.tsv').exists()): die(f'no supplemental GL shader library and table at {msl_ios}/gl')

    sdk = tc.ios_sdk() or die('no iPhoneOS SDK: set NXW_IOS_SDK (win/sdk/extract_xip.py extracts it from Xcode.xip)')
    clang = tc.llvm_tool('clang') or die('no clang: install LLVM for Windows (https://github.com/llvm/llvm-project/releases)')
    if not tc.llvm_tool('ld64.lld'): die('no ld64.lld in the LLVM folder')
    sdk_ver, sdk_build = tc.sdk_settings(sdk)
    t(f'app: {name} {version} ({bundle_id}), language {lang}{", frame-rate counter on" if show_fps else ""}; SDK {sdk.name} {sdk_ver} {sdk_build}')

    base = w / 'build/ios/win'
    gen, app = base / 'Gen', base / 'Payload/DmIOS.app'
    if gen.exists(): shutil.rmtree(gen)
    if app.exists(): shutil.rmtree(app)
    (gen / 'profile').mkdir(parents=True); app.mkdir(parents=True)
    t('generate Gen/ (profile header, host shaders, embedded modules, tables)')
    py(DM / 'games/game.py', 'header', game, gen / 'profile/game_profile.h')
    msl_h_dir = host_msl(gen)
    jit = romfs.parent / 'jit/jit.img'   # the nn::jit image (dm/tools/jit_capture.py), beside the RomFS
    flags = py(IOS / 'tools/gen_embed.py', *(['--jit', jit] if jit.exists() else []), patched, gen / 'embed.S', *mods)
    es = gen / 'embed.S'
    es.write_text(re.sub(r'\.incbin "([^"]*)"', lambda m: '.incbin "' + m.group(1).replace('\\', '/') + '"', es.read_text(encoding='utf-8')), encoding='utf-8')   # assembler strings take \ as an escape

    dmres = app / 'dm'; dmres.mkdir()
    for pat in ('*.fixups.tsv', '*.gates.tsv', '*.cuts.tsv', '*.obs.tsv', '*.exefs.tsv'):
        for f in patched.glob(pat): shutil.copy2(f, dmres)
    if (patched / 'nro.tsv').exists(): shutil.copy2(patched / 'nro.tsv', dmres)
    if gfx in ('vulkan', 'gl'):
        if (gd / 'shader_map.tsv').exists(): shutil.copy2(gd / 'shader_map.tsv', dmres)   # optional empty NVN table
    else:
        for f in ('shader_map.tsv', 'c1_full.tsv'):
            if capture and not (gd / f).exists(): continue   # a capture IPA has no shader build: the tables it would stamp may not exist yet
            shutil.copy2(gd / f, dmres)
        if (gd / 'cb_extent.tsv').exists(): shutil.copy2(gd / 'cb_extent.tsv', dmres)
        else: t(f'no {gd}/cb_extent.tsv: the host copies whole uniform bindings')
        # the shader pairs, beside the shader map where the pipeline prebuild reads them (nvn_mtl.m pso_prebuild): without them the app makes no pulling bases (build_ipa.sh)
        for f in ('shader_pairs.tsv', 'pso_pairs.tsv'):
            if (gd / f).exists(): shutil.copy2(gd / f, dmres)
    if (gd / 'pso_manifest.tsv.gz').exists(): shutil.copy2(gd / 'pso_manifest.tsv.gz', dmres)
    elif (gd / 'pso_manifest.tsv').exists(): shutil.copy2(gd / 'pso_manifest.tsv', dmres)
    else: t(f'no {gd}/pso_manifest.tsv(.gz): no bundled prewarm seed list')
    t('launcher: ' + py(DM / 'games/settings.py', game, patched, vnacp, dmres / 'launcher.json', env=dict(env, GFXAPI=gfx)))
    if vnacp.exists(): shutil.copy2(vnacp, dmres / 'control.nacp')   # the host answers control-property queries from it (hle_fs.c control_read)
    else: t(f'[RED] no control data at {vnacp}: fs::GetCacheStorageMax fails in the app')
    # The pipeline archive made offline (dm/gfx/tools/pso_offline.py, as build_ipa.sh): the base of every shader pair compiled by metal-tt (Metal Developer Tools for Windows has it).
    # The prewarm lists' pipelines need a Mac host (pso_offline.py --prewarm-host), so this build leaves them to the device's first start
    pso = None
    gpus = py(DM / 'games/game.py', 'pso-gpus', game)
    if gfx == 'nvn' and not capture and gpus and gpus != 'none' and (gd / 'shader_pairs.tsv').exists():
        pso = w / 'build/ios/pso/bundle'
        t(f'pipeline archive for {gpus} (metal-tt; minutes when its inputs changed)')
        r = subprocess.run([sys.executable, str(DM / 'gfx/tools/pso_offline.py'), '--game', game, '--msl', str(msl_ios / msldir), '--out', str(pso), '--work', str(w / 'build/ios/pso/work'),
                            '--gpu', gpus] + (['--os-min', env['DM_PSO_IOS_MIN']] if env.get('DM_PSO_IOS_MIN') else []))
        if r.returncode:   # an optimization: the device builds the bases on its first start without it (build_ipa.sh)
            t('[RED] pipeline archive: pso_offline.py failed; the app is built without one and the device builds its pipeline bases on its first start (DM_PSO_GPUS=none skips this step)')
            shutil.rmtree(pso, ignore_errors=True); pso = None
    elif gfx == 'nvn': t('no pipeline archive (' + (f'DM_PSO_GPUS={gpus}' if 'DM_PSO_GPUS' in env else f'GPUS={gpus or "none"}')
                         + ('' if (gd / 'shader_pairs.tsv').exists() else ', no shader_pairs.tsv') + ')')
    # The packed language (DMLanguage) is the Game language row's default, which settings.py makes the game's first language when it lacks DM_LANG
    lj = json.loads((dmres / 'launcher.json').read_text(encoding='utf-8'))
    ld = next((s['default'] for s in lj.get('settings', []) if s.get('env') == 'DM_LANG'), '')
    if ld and ld != lang: t(f'game language: the game has no {lang}; packing {ld}, its first'); lang = ld
    if env.get('DM_ENV_FILE'): shutil.copy2(env['DM_ENV_FILE'], dmres / 'env.txt')
    (dmres / 'font').mkdir()
    font = tc.std_font() or die('no standard font: set STD_FONT to a TTF with broad Unicode coverage')
    letters = tc.letter_font() or die('no bold TTF for the button icons: set LETTER_FONT')
    py('-c', 'import sys; sys.path.insert(0, sys.argv[1]); import make_shared_fonts as f; f.build(sys.argv[2], sys.argv[3], sys.argv[4])', DM / 'tools', dmres / 'font', font, letters)
    t(f'shared fonts: {font} (button icons: {letters})')

    files, incs, defs = host_sources(gen / 'profile', msl_h_dir)
    files += app_sources() + [es.resolve()]
    fws = frameworks(sdk, files)
    build_compat_rt(clang, sdk)
    objs = compile_all(clang, sdk, files, incs + [(IOS / 'Sources').resolve()], defs, base / 'obj', [])   # the win/ios stand-ins include the iOS headers (DmGameMenu.h, DmRotation.h)
    link(clang, sdk, objs, fws, flags.split(), app / 'DmIOS')
    # The entitlements the app asks for, in an ad-hoc signature of its own (win/macho_sign.py): the player's signing tool keeps those its Apple ID allows. Increased Memory Limit
    # is free to enable on an App ID (SideInstaller does it), but SideStore installs only what the executable asks for: unsigned, it asked for nothing
    if env.get('NXW_ENTITLEMENTS', '1') != '0':
        import macho_sign
        ents = {'com.apple.developer.kernel.increased-memory-limit': True}
        t(f'entitlements asked for: {", ".join(ents)} (' + str(macho_sign.sign(str(app / 'DmIOS'), bundle_id, ents)) + '-byte ad-hoc signature)')

    icon = Path(env.get('DM_ICON') or romfs.parent / 'icon.jpg')
    icons = icon.exists() and make_icons(icon, app)
    if not icon.exists(): t(f'no app icon ({icon} not found): the home-screen icon stays blank')
    with open(app / 'Info.plist', 'wb') as f:
        pl = info_plist(bundle_id, name, version, gp('app_category'), show_fps, lang, sdk_ver, sdk_build, icons)
        pl['DMTitleID'] = game
        commit = git_commit()
        if commit: pl['DMCommit'] = commit; t(f'source: {commit}')
        if msldir.startswith('b-'): pl['DMChain'] = msldir[2:]
        if env.get('DM_METAL_CAPTURE') == '1': pl['MetalCaptureEnabled'] = True; t('Metal frame capture: enabled (DM_METAL_CAPTURE=1)')   # the host's DM_GPU_CAPTURE switch
        sp = env.get('NXW_SPLIT_DATA', '')
        if sp and sp != '0':   # a split build: the app's "game data needed" screen (win/ios/DataHelp.m) names the data folder and its size
            dname = Path(sp).name if sp not in ('1', 'YES') else out_ipa.stem + '-data'
            msl_src = shader_lib.view(msl_ios / msldir) if msldir.startswith('b-') else msl_ios / msldir
            dsize = sum(n for d in (romfs, msl_src, aoc if aoc and aoc.is_dir() else None) if d for _, _, n in list_files(d))   # listed once, reused by split_data
            pl['NXWDataFolder'] = dname; pl['NXWDataSize'] = f'{dsize / 2**30:.1f} GB' if dsize >= 2**30 else f'{dsize / 2**20:.0f} MB'
        plistlib.dump(pl, f, fmt=plistlib.FMT_BINARY)
    (app / 'PkgInfo').write_bytes(b'APPL????')

    P = 'Payload/DmIOS.app'
    has_aoc = bool(aoc and aoc.is_dir() and any(aoc.iterdir()))
    if has_aoc: t('add-on content: ' + ' '.join(sorted(p.name for p in aoc.iterdir())))
    split = env.get('NXW_SPLIT_DATA', '')
    maps = []
    copy_romfs = env.get('DM_COPY_ROMFS', 'YES') != 'NO'
    skip_bp = not pso and env.get('IOS_PULL', '1') != '1'   # IOS_PULL=0 leaves out the pulling vertex libraries; an app with an offline archive always carries them
    if split and split != '0':
        # Split build: the IPA holds only the app (small, quick to sign and install); the game files and shader libraries go to a data folder the player copies
        # into the app's Documents (dm/ios/Sources/main.m looks for <Documents>/romfs and <Documents>/<folder>/romfs, and takes msl/ and aoc/ beside it)
        data = Path(split) if split not in ('1', 'YES') else out_ipa.with_name(out_ipa.stem + '-data')
        msl_src = msl_ios / msldir
        msl_rel = f'msl/{msldir}'
        if msldir.startswith('b-') and str(shader_lib.view(msl_src)).endswith('.img'): msl_src, msl_rel = shader_lib.image_of(msl_src), f'msl/{msldir}.img'
        split_data(data, {'romfs': romfs, msl_rel: msl_src, **({'aoc': aoc} if has_aoc else {})},
                   f'game\t{game}\nbundle_id\t{bundle_id}\nversion\t{version}\nchain\t{v}\ngfx\t{gfx}\n', name, skip_suffix=('_bp.metallib',) if skip_bp else ())
    else:
        if not copy_romfs:
            t('no game files in the IPA (DM_COPY_ROMFS=NO): the app takes Documents/romfs.img')
            if image:
                ident = w / 'build/ios/pkg/romfs.id'; ident.parent.mkdir(parents=True, exist_ok=True)
                ident.write_text(py('-I', DM / 'tools/romfs_image.py', '--identity', romfs, game, version, pkg or '') + '\n', encoding='utf-8')
                maps.append(f'{P}/romfs.id={ident}')
        else: maps.append(f'{P}/romfs.img={romfs}' if image else f'{P}/romfs={romfs}')   # main.m romfs_locate opens <App>/romfs.img (build_ipa.sh)
        if has_aoc: maps.append(f'{P}/aoc={aoc}')
        maps.append(f'{P}/msl/{msldir}={msl_ios / msldir}')
        if gfx == 'nvn' and (gd / 'gl_capture.tsv').is_file() and (gd / 'gl_capture.tsv').stat().st_size: maps.append(f'{P}/msl/gl={msl_ios / "gl"}')
    if pso: maps.append(f'{P}/pso={pso}')
    for sub, what in (('html', 'offline HTML pages'), ('jit', 'nn::jit image'), ('romfs_programs', 'other programs\' RomFS')):   # beside the RomFS (build_ipa.sh)
        if (romfs.parent / sub).is_dir(): maps.append(f'{P}/{sub}={romfs.parent / sub}'); t(f'{what}: {romfs.parent / sub}')
    maps.append(f'{P}={app}')
    t('pack IPA (already-compressed game files stored, everything else deflated)')
    skip = [x for s in ('_CodeSignature', 'embedded.mobileprovision', 'msl', 'aoc', 'romfs', 'romfs.img', 'romfs.id', 'html', 'jit', 'romfs_programs', 'pso') for x in ('--skip', f'{P}/{s}')]
    r = subprocess.run([sys.executable, str(IOS / 'tools/pack_ipa.py'), str(out_ipa), '--store', gp('zip_store'), '--exec', f'{P}/DmIOS', *skip,
                        *(['--skip-suffix', '_bp.metallib'] if skip_bp else []), *(['--shader-files'] if env.get('DM_SHADER_FILES') == '1' else []), *maps])
    if r.returncode: die('pack_ipa')
    sz = out_ipa.stat().st_size; t(f'done: {out_ipa} ({sz / 2**30:.1f} GB)' if sz >= 2**30 else f'done: {out_ipa} ({sz / 2**20:.1f} MB)')


if __name__ == '__main__':
    main()
