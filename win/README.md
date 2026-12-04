# nxnative on Windows

This folder builds the same IPA as `scripts/build_ipa_from_nsp.py` on a Windows 10/11 PC, with no Mac or Xcode.
The pipeline itself is unchanged: the upstream script runs as-is. Only the steps that call macOS tools are replaced, at the subprocess boundary.

Status: **an IPA built this way runs on a device.** Balatro was built on Windows 11, sideloaded and played on an iPad (A16, iPadOS 27); Megabyte Punch is under test. The player-facing guide is the repository's [README.md](../README.md). See also [Open risks](#open-risks).

Verified on Windows 11 with LLVM 23.1.4, Metal Developer Tools for Windows 6.2 (`metal 32023.850`) and the iPhoneOS 27.1 SDK from `Xcode_27.1.xip`:

- **Shaders:** a test MSL shader compiles to `.metallib` for both `air64-apple-ios18.0` and macOS.
- **Compile:** `win/compile_check.py` compiles all 353 app sources (after the 2026-12 upstream merge): host, NVN-on-Metal 4, libvpx, dav1d (with its arm64 assembly), opus, the iOS front end and the `win/ios` stand-ins for its Swift sources.
- **Link:** `ld64.lld` links the app with no undefined symbols (through a response file: the object list passes Windows' command-line limit). The SDK's stubs list only `arm64e`, and `arm64` links against them. With a synthetic rewritten module, `gen_embed.py`'s sections and the `-segprot` W segment come out as on a Mac.
- **Unit tests:** `win/tests/test_win.py` passes.

The upstream merge of 2026-12 (2,683 upstream commits) was checked as far as a PC with no game and no device can: the app compiles and links, the tests and `dm/tools/tests/test_docs.py` pass, the tool lock matches, and the NSP script loads under the driver. No game has been built or played on it yet.

## How each macOS step is replaced

| Upstream step (Mac) | Windows replacement | Where |
|---|---|---|
| `xcrun -sdk iphoneos/macosx metal`, `metallib` | Apple's **Metal Developer Tools for Windows** (`metal.exe`, `metallib.exe`). `-mios-version-min=X` becomes `-target air64-apple-iosX`. | `win/xcrun.py` |
| `xcodegen` + `xcodebuild` (C, ObjC, asm, Swift) | **LLVM clang** (`-target arm64-apple-ios26.0 -isysroot iPhoneOS.sdk`), one compile per file, linked by **ld64.lld** | `win/build_app.py` |
| `Launcher.swift`, `LauncherSettings.swift` (SwiftUI) | `win/ios/Launcher.m`: a UIKit port with the same `dm_show_launcher` contract and model (fixed keys from `DM_ENV_FILE_KEYS` / `DM_ENV_LAUNCH_KEYS`, `DM_SAVED_CHOICES`, `needs` sub-settings, `DM_APP_DM`, rotation, the 120 Hz frame-rate options), so no Swift toolchain is needed. Not ported: users, cloud saves, LAN play, the prewarm-list rows | `win/ios/Launcher.m` |
| `GameMenu.swift`, `PrewarmUpload.swift` | `win/ios/GameMenu.m` (`dm_game_menu`: screenshot, controller layout, the live settings); `win/ios/PrewarmUpload.m` (the prewarm-list upload is not ported: a no-op) | `win/ios/` |
| Darwin compiler-rt (`@available`) | `win/ios/compat_rt.c` (`__isPlatformVersionAtLeast` through `_availability_version_check`), used only when LLVM has no `libclang_rt.ios.a` | `win/ios/compat_rt.c` |
| `actool` asset catalog | loose PNG icons named in `CFBundleIcons`, scaled by Pillow | `win/build_app.py` |
| `sips`, `plutil` | Pillow, `plistlib` | `win/build_app.py` |
| `gen_build.py` (`make -n -B dmhost`: source list) | the `dm/host/Makefile` source rules, reproduced: `SRC` / `GFX` and the libvpx, dav1d and opus rules with their header paths and defines. The build stops with a message if those lines change. The host's Metal shader header comes from `host_msl.py` as the Makefile's `host_msl` rule makes it | `build_app.host_sources()`, `host_msl()` |
| `dmsh_xlate`, `nx_extract` (NativeAOT Mach-O) | `dotnet dmsh_xlate.dll` / `dotnet nx_extract.dll`: upstream's sources built for .NET with the same `XlateSourceSha`, so `--source-sha` matches. `dmsh_chain.lock` keeps upstream's translator hash; only its `spirv-cross` and Metal lines are this PC's (`tool_lock.py --update-lock`) | `win/pyshim/sitecustomize.py` |
| `which`, `python3`, `ctypes.CDLL(None)` (clonefile) | `shutil.which`, the current Python, an empty library (falls back to plain copies) | `win/pyshim/sitecustomize.py` |
| `fcntl.flock` (`shader_cache.py`, `tree_tar.py`), `signal.SIGHUP` | `win/pyshim/nxw_fcntl.py` (flock on `LockFileEx`); `SIGHUP` is `SIGBREAK` | `win/pyshim/` |
| `os.pread`; forked worker pools (`multiprocessing` `fork`, `signal.pthread_sigmask`: `patch_nso.py`, `dmsh_build.py`) | `os.pread` on `ReadFile` at an offset; `DM_REWRITE_J=1` and `DMSH_PROCS=0` by default (one rewrite process, shaders finished in threads) | `win/pyshim/sitecustomize.py` |
| paths with spaces given to the Metal tools (Apple's `metal.exe` splits them, quoted or not) | the folder is reached through a directory junction without spaces (`%LOCALAPPDATA%\nxw_nospace`); `metal.exe` then prints a harmless "Rename failed" per output and copies it | `win/pyshim/sitecustomize.py` |
| process groups (`proc_group.py`: `killpg`, `select()` on the output pipe) | the process tree from a Toolhelp snapshot, ended with `TerminateProcess` (no graceful SIGTERM on Windows), read by a thread | `win/proc_group_win.py` |
| Unix modes in the IPA (the executable's x bit) | `pack_ipa.py --exec`: on Windows, folders are packed as 755, the executable as 755, other files as 644 | `dm/ios/tools/pack_ipa.py` |
| iPhoneOS SDK from Xcode | `win/sdk/extract_xip.py` streams `Xcode_26.xip` (xar, then pbzx, then cpio) and writes only `iPhoneOS.sdk` | `win/sdk/extract_xip.py` |

These steps already run on Windows as they are: the NSO rewriter (`patch_nso.py`), shader translation (`dmsh_xlate`), spirv-cross, reflection and tables (`dmsh_build.py`, `c1_guard.py`, `cb_extent.py`), and `pack_ipa.py`.

### LÖVE games without the Mac host

Upstream gets Balatro's shaders by booting it in the Mac host with `DM_GL_CAPTURE`. `win/love_shaders.py` makes them offline instead:

1. It reads LÖVE's `wrap_GraphicsShader.lua`, which love-nx embeds in `main` as text.
2. It takes the GLSL blocks out of that file.
3. It assembles the same sources `love.graphics._shaderCodeToGLSL` would: the default shaders, plus one shader per `resources/shaders/*.fs`.

The four default shaders match the hashes in the profile's `gl_capture.tsv` byte for byte. On v0, the 31 game stages differ from the table only because v0's `.fs` files differ from 1.1.3's.

### What still needs a Mac

Some games make shaders only at run time, and to get them the pipeline boots the game's own arm64 code in the Mac host. No Windows PC can do this, so for these games the Windows build stops with a message:

- GLSLC capture (Fire Emblem: Three Houses)
- Vulkan capture (Super Mario Galaxy)
- Unreal and Oodle decoding (Pokémon Legends: Z-A, PlatinumGames PKZ games, DRAGON QUEST XI S, …)

The detection rules are in `dm/games/profile_guess.py`. The other games do not need this step, for example Mario Wonder, Odyssey, Mario Kart 8 Deluxe and Zelda BotW/TotK.

## Prerequisites

Run `python win/doctor.py`. It lists what is missing and where to get it:

1. **Python 3.10+**, then: `python -m pip install lz4 capstone fonttools pillow unicorn "backports.zstd; python_version < '3.14'"` (`unicorn` runs a game's own Oodle decoder, `win/oodle_emu.py`: only games with Oodle-compressed shaders need it)
2. **.NET SDK 10** (x64)
3. **LLVM for Windows** 20 or later (`LLVM-*-win64.exe`; it includes `clang.exe` and `ld64.lld.exe`)
4. **Metal Developer Tools for Windows**, from developer.apple.com/download (free Apple ID)
5. **iPhoneOS 26 SDK**: download `Xcode_26.x.xip` from developer.apple.com/download (free Apple ID), then run `python win/sdk/extract_xip.py Xcode_26.x.xip`. Copying `iPhoneOS.sdk` from a Mac also works.
6. **spirv-cross** and **zstd**, Windows builds (the Vulkan SDK has spirv-cross and glslangValidator; zstd has releases on GitHub)
7. Optional: `STD_FONT`, a TTF with broad Unicode coverage for the shared-font stand-in. The default is Windows' Arial.

If a tool is not found automatically, set its path in `win/toolchain.json` (copy `win/toolchain.example.json`) or with `NXW_<KEY>` environment variables.

Licences: Apple's Xcode and SDK agreement covers how its SDK and tools may be used. Read it before you use them on non-Apple hardware.

## Build

```
python win/build_ipa_windows.py D:\Games\MarioWonder -k D:\keys\prod.keys
```

The options are the upstream script's (`-h`). Only `--platform ios` exists here. The IPA is unsigned, as upstream: sign it with your sideloading tool (Sideloadly on Windows, AltStore, …), with the Increased Memory Limit capability where the tool offers it.

### Notes on the tools

- **Metal Developer Tools for Windows 5.x and 6.x** ship one toolchain in `bin/` for every target, and the `-target` triple picks the OS. 4.x had separate `ios/` and `macos/` folders. `win/toolchain.py` finds either layout.
- **Xcode 27's `.xip`** is a sorted, deduplicated cpio (Metadata `xbs_sortcpio`). Only one entry of each hard-linked inode carries the bytes; the others hold a `NULLcanary` placeholder of the same size. `extract_xip.py` reads the archive twice: the first pass finds the entry that carries each inode's bytes, the second writes them to every SDK path. The extractor also resolves symlinks that point through other symlinks (`Headers → Versions/Current/Headers`).
- **Line endings:** the checkout must keep LF (see `.gitattributes`). The shader chain hashes source bytes, so a CRLF checkout breaks `dmsh_xlate --source-sha`.

## Open risks

These risks remain until a real game is built and played. Check each one in this order:

1. **Shader libraries on the device:** they come from the Windows compiler (`32023.850`; upstream locks Xcode's `32023.921`). They must load and render on iOS 26+ (`newLibraryWithURL`). `own_compilers.py` accepts the different compiler.
2. **The real game modules:** sections hundreds of MB large, linked by `ld64.lld`, then signed by the sideloading tool.
3. **Icons without an asset catalog** on iOS 26.
4. **The launcher port** (`Launcher.m`) must behave like `Launcher.swift`, and `GameMenu.m` like `GameMenu.swift`.
5. **The port's device features on upstream's newer graphics code** (2026-12 merge): BC textures decoded on the CPU for A16 and older GPUs (upstream refuses those devices; here the texture upload, the buffer→texture copy and the device checks let them through), the memory guard's 30 fps cap and the texture memory saver. They compile and link; none has run on a device since the merge.
6. **Process groups on Windows** (`proc_group_win.py`): a stopped build ends its tools at once (no grace period), and a tool that started processes of its own in another way may be missed.

The `rea` MCP (github.com/morluto/rea) is optional. It helps compare a Windows-built Mach-O with a Mac-built one (load commands, sections, symbols) when a step above fails.
