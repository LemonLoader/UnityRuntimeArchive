#!/usr/bin/env python3
"""Build a BepInEx-style Unity archive for exact Unity versions.

Layout written under --out (swap the base URL and it mirrors unity.bepinex.dev,
except keys are the FULL version string, e.g. 2019.4.41f2):
    libraries/<version>.zip            UnityEngine*.dll managed assemblies
    android/<version>/<abi>.zip        libunity.so (IL2CPP Release, symbols merged)
    _manifest/<version>.json           sources + sha256 of every output file

Recipe (byte-identical to unity.bepinex.dev on 5.3.8, 5.6.7, 2017.4.40,
2018.4.36, 2019.2.23, 2019.3.1, 2019.4.40, 2020.3.48, 2021.3.40, 2022.3.50, 6000.0.30):
  libraries = every UnityEngine*.dll of ONE player, chosen per version by
              reproducing BepInEx's zip (cached in <out>/_sources.json):
                linux:   Variations/linux64_{withgfx,player}_nondevelopment_mono/Data/Managed
                windows: Variations/win64_[player_]nondevelopment_mono/Data/Managed
  android   = eu-unstrip(Variations/il2cpp/Release/Libs/<abi>/libunity.so,
                         Variations/il2cpp/Release/Symbols/<abi>/libunity.sym.so)
  Unity 2020+ Windows installers use an NSIS variant 7-Zip cannot read; the
  macOS .pkg of the same module is used instead (xar -> gzip -> cpio).
  NOTE: siblings can share identical libraries (2019.4.41 f1 == f2) while
  their libunity.so differs, so "bepinex_holds" in _sources.json is only the
  first sibling that matched; clients should prefer the full-version keys.

Requires: Python 3.8+, 7-Zip (7z.exe) on PATH or in Program Files, and
elfutils' eu-unstrip (native, or inside WSL: `sudo apt install elfutils`).
Usage:
    python unity_archive.py --out X:\\UnityArchive --verify 2019.4.40f1
    python unity_archive.py --out X:\\UnityArchive --list missing.txt ambiguous.txt
    python unity_archive.py --out X:\\UnityArchive 2019.4.41f2 2022.3.62f3
Run --verify first: it rebuilds a version BepInEx already hosts and compares
file-by-file, which proves the extraction rules match what you need.
"""
import argparse, hashlib, io, json, os, re, shutil, subprocess, sys
import time, urllib.error, urllib.parse, urllib.request, zipfile
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path

API = "https://services.api.unity.com/unity/editor/release/v1/releases"
BEPIN_BASE = "https://unity.bepinex.dev"   # only used by --verify

# ---- extraction rules (adjust here if --verify shows a difference) ----------
# libraries: BepInEx ships every UnityEngine*.dll of ONE of two players, and
# which one varies per version (no era rule: 2019.2.23 linux, 2019.3.1 windows,
# 2019.4.40 linux, 2018.4.36 windows ...). The script therefore detects it per
# version group by reproducing BepInEx's zip (see decide_lib_source).
#   linux   = Variations/linux64_withgfx_nondevelopment_mono/Data/Managed
#             from the "linux-mono" / "linux" module
#   windows = Variations/win64_nondevelopment_mono/Data/Managed from the
#             "windows" module (5.x) or the Windows editor's
#             PlaybackEngines/windowsstandalonesupport (or Mac "windows-mono")
LIB_CANDIDATES = ("linux", "windows")          # tried in this order (cheap first)
LINUX_MANAGED_RE = re.compile(r"(^|/)Variations/(linux64_(?:withgfx_|player_)nondevelopment_mono)"
                              r"/Data/Managed/(UnityEngine[^/]*\.dll)$", re.I)
WIN_MANAGED_RE = re.compile(r"(^|/)Variations/(win64_(?:player_)?nondevelopment(?:_mono)?)"
                            r"/Data/Managed/(UnityEngine[^/]*\.dll)$", re.I)
# android: group 2 = ABI
ANDROID_LIB_RE = re.compile(r"(^|/)Variations/il2cpp/Release/Libs/([^/]+)/libunity\.so$", re.I)
ANDROID_SYM_RE = re.compile(r"(^|/)Variations/il2cpp/Release/Symbols/([^/]+)/libunity\.sym\.so$", re.I)
# -----------------------------------------------------------------------------

FINAL = re.compile(r"f\d+(c\d+)?$")
UA = {"User-Agent": "unity-archive/1"}


def log(*a):
    print(time.strftime("%H:%M:%S"), *a, flush=True)


# ---------------------------------------------------------------- Unity API --
def http_json(url):
    for i in range(4):
        try:
            with urllib.request.urlopen(urllib.request.Request(url, headers=UA), timeout=60) as r:
                return json.load(r)
        except Exception:
            if i == 3:
                raise
            time.sleep(2 * (i + 1))


def pick_sources(release):
    """{platform: (editor_url, editor_size, {module_id: (url, size)})}
    for WINDOWS and MAC_OS (x86_64 preferred)."""
    best = {}
    for d in release.get("downloads", []):
        plat = str(d.get("platform", "")).upper()
        rank = {"X86_64": 0, "X86": 1}.get(str(d.get("architecture", "X86_64")).upper())
        if plat not in ("WINDOWS", "MAC_OS") or rank is None or not d.get("url"):
            continue
        if plat not in best or rank < best[plat][0]:
            best[plat] = (rank, d)
    if "WINDOWS" not in best:
        raise RuntimeError("no Windows editor download in API")
    out = {}
    for plat, (_, d) in best.items():
        mods = {str(m.get("id", "")).lower(): (m.get("url"), m.get("downloadSize"))
                for m in d.get("modules", []) if m.get("url")}
        out[plat] = (d["url"], d.get("downloadSize"), mods)
    return out


def release_info(version):
    q = urllib.parse.urlencode({"version": version, "limit": 25})
    data = http_json(f"{API}?{q}")
    for r in data.get("results", []):
        if r.get("version") == version:
            return r
    raise RuntimeError(f"{version}: not returned by Unity release API")


# --------------------------------------------------------------- downloading --
def to_bytes(s):
    """API sizes may be ints, numeric strings, or {"value":N,"unit":"BYTE"}.
    Returns an int only when it is certainly bytes; otherwise None (no check)."""
    if isinstance(s, dict):
        unit = str(s.get("unit", "BYTE")).upper()
        s = s.get("value") if unit in ("BYTE", "BYTES", "B") else None
    try:
        return int(s) if s is not None else None
    except (TypeError, ValueError):
        return None


def download(url, dest, expect_size=None):
    """Resumable download. Integrity = the server's own byte count
    (Content-Length / Content-Range). The API's size is only a sanity warning,
    because Unity's listed sizes can be off by a few hundred bytes. A finished
    file is NEVER deleted."""
    dest.parent.mkdir(parents=True, exist_ok=True)
    if dest.exists():
        return dest
    part = dest.with_suffix(dest.suffix + ".part")
    total = None
    for attempt in range(12):
        have = part.stat().st_size if part.exists() else 0
        hdr = dict(UA)
        if have:
            hdr["Range"] = f"bytes={have}-"
        try:
            with urllib.request.urlopen(urllib.request.Request(url, headers=hdr), timeout=60) as r:
                cr = r.headers.get("Content-Range")
                if r.status == 206 and cr and "/" in cr and cr.rsplit("/", 1)[1].isdigit():
                    total = int(cr.rsplit("/", 1)[1])
                elif r.status == 200:
                    have = 0                      # server ignored Range: restart
                    total = int(r.headers["Content-Length"]) if r.headers.get("Content-Length") else None
                with open(part, "ab" if have else "wb") as f:
                    shutil.copyfileobj(r, f, 1 << 20)
        except urllib.error.HTTPError as e:
            if e.code == 416 and have:            # nothing left to send
                total = have
            else:
                log(f"  download retry {attempt + 1}: {e}")
                time.sleep(3 * (attempt + 1))
                continue
        except Exception as e:
            log(f"  download retry {attempt + 1}: {e}")
            time.sleep(3 * (attempt + 1))
            continue
        size = part.stat().st_size
        if total is None or size == total:
            break
        log(f"  incomplete ({size}/{total}), resuming")
    else:
        raise RuntimeError(f"download did not complete: {url} (partial file kept: {part})")
    size = part.stat().st_size
    api = to_bytes(expect_size)
    if api and abs(size - api) > max(4096, api // 100):
        log(f"  WARNING: size {size} differs from API {api} by more than 1%")
    part.replace(dest)
    return dest


# ------------------------------------------------------------------ 7-Zip ---
def find_7z():
    for c in (shutil.which("7z"), shutil.which("7zz"), r"C:\Program Files\7-Zip\7z.exe",
              r"C:\Program Files (x86)\7-Zip\7z.exe"):
        if c and Path(c).exists():
            return c
    sys.exit("7-Zip not found. Install it from 7-zip.org or put 7z.exe on PATH.")


_ARCHIVE_TYPE = {}


def list_members(sevenz, archive):
    out = subprocess.run([sevenz, "l", "-slt", "-sccUTF-8", str(archive)],
                         capture_output=True, text=True, encoding="utf-8", errors="replace")
    if out.returncode not in (0, 1):
        raise RuntimeError(f"7z list failed: {out.stderr[-400:]}")
    names, cur = [], {}
    body = out.stdout.split("\n----------\n", 1)   # skip the archive's own header block
    text = body[1] if len(body) == 2 else ""
    t = re.findall(r"^Type = (.+)$", body[0], re.M)       # last = innermost archive
    _ARCHIVE_TYPE[str(archive)] = t[-1].strip() if t else "?"
    for line in text.splitlines():
        if not line.strip():
            if cur.get("Path") and cur.get("Folder") != "+":
                names.append(cur["Path"])
            cur = {}
        elif " = " in line:
            k, v = line.split(" = ", 1)
            cur[k] = v
    if cur.get("Path") and cur.get("Folder") != "+":
        names.append(cur["Path"])
    return names


def norm(p):
    return p.replace("\\", "/")


def extract(sevenz, archive, members, dest):
    """Extract exactly `members` (raw names from the listing) into dest."""
    dest.mkdir(parents=True, exist_ok=True)
    lst = dest.parent / (dest.name + ".lst")
    lst.write_text("\n".join(members), encoding="utf-8-sig" if os.name == "nt" else "utf-8")
    r = subprocess.run([sevenz, "x", "-y", "-bso0", "-bsp0", "-scsUTF-8", f"-o{dest}",
                        str(archive), f"@{lst}"], capture_output=True, text=True,
                       encoding="utf-8", errors="replace")
    lst.unlink(missing_ok=True)
    if r.returncode not in (0, 1):
        raise RuntimeError(f"7z extract failed: {r.stderr[-400:]}")


class NoAndroid(RuntimeError):
    pass


_LIST_CACHE = {}


def members(sevenz, archive):
    key = str(archive)
    if key not in _LIST_CACHE:
        _LIST_CACHE[key] = list_members(sevenz, archive)
    return _LIST_CACHE[key]


def readable(sevenz, archive):
    """False when 7-Zip only sees the PE stub (Unity 2020+ NSIS variant)."""
    try:
        names = members(sevenz, archive)
    except RuntimeError:
        return False
    return bool(names) and _ARCHIVE_TYPE.get(str(archive)) != "PE"


def pkg_payload(sevenz, pkg, work):
    """macOS .pkg (xar) -> gzip Payload -> cpio file that 7-Zip can list/extract."""
    cpio = pkg.with_suffix(".cpio")
    if cpio.exists():
        return cpio
    with open(pkg, "rb") as f:
        if f.read(4) != b"xar!":
            raise RuntimeError(f"{pkg.name} is not a xar .pkg")
    payloads = [m for m in members(sevenz, pkg) if norm(m).endswith("/Payload") or norm(m) == "Payload"]
    if len(payloads) != 1:
        raise RuntimeError(f"{pkg.name}: expected one Payload, found {payloads}")
    tmp = work / "pkgx"
    shutil.rmtree(tmp, ignore_errors=True)
    extract(sevenz, pkg, payloads, tmp)
    raw = tmp / Path(*norm(payloads[0]).split("/"))
    with open(raw, "rb") as f:
        magic = f.read(4)
    part = cpio.with_suffix(".cpio.part")
    if magic[:2] == b"\x1f\x8b":
        import gzip
        with gzip.open(raw, "rb") as src, open(part, "wb") as dst:
            shutil.copyfileobj(src, dst, 1 << 20)
    elif magic in (b"0707", ):
        shutil.copyfile(raw, part)
    else:
        raise RuntimeError(f"{pkg.name}: unsupported Payload format {magic!r}")
    part.replace(cpio)
    shutil.rmtree(tmp, ignore_errors=True)
    return cpio


def module_archive(sevenz, srcs, mid, work, info, mac_mid=None):
    """Download module `mid` (Windows installer; Mac .pkg if 7-Zip cannot read
    the Windows one) and return a path 7-Zip can list/extract."""
    mac_mid = mac_mid or mid
    win = srcs["WINDOWS"][2].get(mid)
    if win:
        inst = download(win[0], work / f"{mid}.bin", win[1])
        if readable(sevenz, inst):
            info[f"{mid}_url"] = win[0]
            return inst
        log(f"  {mid}: 7-Zip cannot read the Windows installer, using the Mac .pkg")
    mac = srcs.get("MAC_OS", (None, None, {}))[2].get(mac_mid)
    if not mac:
        raise (NoAndroid if mid == "android" else RuntimeError)(f"API lists no usable '{mid}' module")
    info[f"{mid}_url"] = mac[0]
    pkg = download(mac[0], work / f"{mac_mid}.pkg", mac[1])
    return pkg_payload(sevenz, pkg, work)


def editor_archive(sevenz, srcs, work, info):
    url, size, _ = srcs["WINDOWS"]
    inst = download(url, work / "editor.bin", size)
    if not readable(sevenz, inst):
        raise RuntimeError("7-Zip cannot read the Windows editor installer")
    info["editor_url"] = url
    return inst


# ------------------------------------------------------------------ zipping --
def write_zip(path, files):
    """files: {arcname: Path}. Sorted, fixed timestamps (reproducible)."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    with zipfile.ZipFile(tmp, "w", zipfile.ZIP_DEFLATED, compresslevel=9) as z:
        for arc in sorted(files):
            zi = zipfile.ZipInfo(arc, (1980, 1, 1, 0, 0, 0))
            zi.compress_type = zipfile.ZIP_DEFLATED
            zi.external_attr = 0o644 << 16
            z.writestr(zi, files[arc].read_bytes())
    tmp.replace(path)


def sha256(p):
    h = hashlib.sha256()
    with open(p, "rb") as f:
        for b in iter(lambda: f.read(1 << 20), b""):
            h.update(b)
    return h.hexdigest()


# ------------------------------------------------------------------ pipeline --
def lib_archive(sevenz, srcs, cand, work, info):
    """(archive path, regex, member filter) for a library candidate."""
    win, mac = srcs["WINDOWS"][2], srcs.get("MAC_OS", (0, 0, {}))[2]
    if cand == "linux":
        for mid in ("linux-mono", "linux"):
            if mid in win or mid in mac:
                return module_archive(sevenz, srcs, mid, work, info), LINUX_MANAGED_RE, None
        raise RuntimeError("no Linux module in API")
    if "windows" in win:                                   # 5.x separate module
        return module_archive(sevenz, srcs, "windows", work, info), WIN_MANAGED_RE, None
    # skip the ~2-3 GB editor when this version's smaller Windows installers
    # already proved unreadable (same NSIS variant)
    new_nsis = any(not readable(sevenz, b) for b in work.glob("*.bin") if b.name != "editor.bin")
    try:
        if new_nsis:
            raise RuntimeError("Windows installers of this version are unreadable")
        return (editor_archive(sevenz, srcs, work, info), WIN_MANAGED_RE,
                lambda n: "/windowsstandalonesupport/" in n.lower())
    except RuntimeError:
        for mid in ("windows-mono", "windows"):
            if mid in mac:
                return module_archive(sevenz, srcs, mid, work, info, mac_mid=mid), WIN_MANAGED_RE, None
        raise


def lib_members(sevenz, archive, regex, filt):
    """{folder: [members]} of UnityEngine*.dll in matching player folders."""
    by_dir = {}
    for m in members(sevenz, archive):
        n = norm(m)
        mm = regex.search(n)
        if mm and (filt is None or filt(n)):
            by_dir.setdefault(mm.group(2), []).append(m)
    if not by_dir:
        raise RuntimeError(f"no files match {regex.pattern}")
    if len(by_dir) > 1:
        raise RuntimeError(f"several player folders match: {sorted(by_dir)}")
    return next(iter(by_dir.items()))


def lib_files(sevenz, archive, regex, filt, ex):
    folder, mem = lib_members(sevenz, archive, regex, filt)
    shutil.rmtree(ex, ignore_errors=True)
    extract(sevenz, archive, mem, ex)
    return folder, {regex.search(norm(m)).group(3): ex / Path(*norm(m).split("/")) for m in mem}


import threading
_KEY_LOCKS, _GLOBAL_LOCK = {}, threading.Lock()


def key_lock(key):
    with _GLOBAL_LOCK:
        return _KEY_LOCKS.setdefault(key, threading.Lock())


def group_versions(key):
    q = urllib.parse.urlencode({"version": key, "limit": 25})
    return sorted(r["version"] for r in http_json(f"{API}?{q}").get("results", [])
                  if FINAL.sub("", r["version"]) == key)


def default_source(version):
    return "windows" if int(version.split(".")[0]) < 2019 else "linux"


def decide_lib_source(version, out, workroot, sevenz):
    """Find which player BepInEx used for this version's key by reproducing its
    zip from any sibling (f1/f2/...) and either candidate. Cached in
    <out>/_sources.json. Returns the decision dict."""
    key = FINAL.sub("", version)
    db = out / "_sources.json"
    with key_lock(key):
        with _GLOBAL_LOCK:
            known = json.loads(db.read_text()) if db.exists() else {}
        if key in known:
            return known[key]
        raw = fetch_bytes(f"{BEPIN_BASE}/libraries/{key}.zip")
        dec = None
        if raw is None:
            dec = {"source": default_source(version), "verified": False,
                   "reason": "BepInEx has no libraries zip for this key"}
        else:
            ref = zip_hashes(raw)
            ref = {n.rsplit("/", 1)[-1]: h for n, h in ref.items()}
            sibs = [version] + [v for v in group_versions(key) if v != version]
            for cand in LIB_CANDIDATES:
                for sv in sibs:
                    w = workroot / sv
                    try:
                        srcs = pick_sources(release_info(sv))
                        arc, regex, filt = lib_archive(sevenz, srcs, cand, w, {})
                        _, files = lib_files(sevenz, arc, regex, filt, w / f"decide_{cand}")
                        mine = {n: sha256(p) for n, p in files.items()}
                    except Exception as e:
                        log(f"  decide {key}: {cand} from {sv} unavailable: {e}")
                        continue
                    finally:
                        shutil.rmtree(w / f"decide_{cand}", ignore_errors=True)
                    if mine == ref:
                        dec = {"source": cand, "verified": True, "bepinex_holds": sv}
                        break
                    log(f"  decide {key}: {cand} from {sv} does not match BepInEx")
                if dec:
                    break
            if not dec:
                dec = {"source": default_source(version), "verified": False,
                       "reason": "no candidate reproduces BepInEx's zip"}
        log(f"  {key}: libraries source = {dec}")
        with _GLOBAL_LOCK:
            known = json.loads(db.read_text()) if db.exists() else {}
            known[key] = dec
            db.parent.mkdir(parents=True, exist_ok=True)
            db.write_text(json.dumps(known, indent=2, sort_keys=True))
        return dec


def build_libraries(sevenz, srcs, cand, work, out_zip, info):
    arc, regex, filt = lib_archive(sevenz, srcs, cand, work, info)
    folder, files = lib_files(sevenz, arc, regex, filt, work / "libs")
    write_zip(out_zip, files)
    return folder, len(files)


def to_wsl(p):
    p = str(Path(p).resolve())
    return f"/mnt/{p[0].lower()}{p[2:]}".replace("\\", "/")


_UNSTRIP = None


def find_unstrip():
    """[argv prefix], path converter for elfutils eu-unstrip (native or WSL)."""
    global _UNSTRIP
    if _UNSTRIP is None:
        native = shutil.which("eu-unstrip")
        if native:
            _UNSTRIP = ([native], str)
        elif shutil.which("wsl") and subprocess.run(
                ["wsl", "-e", "eu-unstrip", "--version"], capture_output=True).returncode == 0:
            _UNSTRIP = (["wsl", "-e", "eu-unstrip"], to_wsl)
        else:
            sys.exit("eu-unstrip (elfutils) not found natively or in WSL. "
                     "Install it: wsl sudo apt install elfutils")
    return _UNSTRIP


def unstrip(stripped, symbols, dest):
    argv, conv = find_unstrip()
    r = subprocess.run(argv + ["-o", conv(dest), conv(stripped), conv(symbols)],
                       capture_output=True, text=True, errors="replace")
    if r.returncode != 0 or not dest.exists():
        raise RuntimeError(f"eu-unstrip failed: {(r.stderr or r.stdout)[-400:]}")


def build_android(sevenz, installer, work, out_dir):
    libs, syms = {}, {}
    for m in members(sevenz, installer):
        n = norm(m)
        if (mm := ANDROID_LIB_RE.search(n)):
            libs[mm.group(2)] = m
        elif (mm := ANDROID_SYM_RE.search(n)):
            syms[mm.group(2)] = m
    if not libs:
        raise NoAndroid("no Variations/il2cpp/Release/Libs/<abi>/libunity.so in Android module "
                           "(no IL2CPP Android player in this version?)")
    ex = work / "android"
    extract(sevenz, installer, list(libs.values()) + list(syms.values()), ex)
    result = {}
    for abi, m in sorted(libs.items()):
        lib = ex / Path(*norm(m).split("/"))
        if abi in syms:
            merged = ex / f"merged_{abi}.so"
            unstrip(lib, ex / Path(*norm(syms[abi]).split("/")), merged)
            result[abi] = "unstripped"
        else:
            merged = lib
            result[abi] = "stripped (no libunity.sym.so)"
            log(f"  WARNING {abi}: no symbols file, shipping stripped libunity.so")
        write_zip(out_dir / f"{abi}.zip", {"libunity.so": merged})
    return result


def process(version, out, workroot, sevenz, only, keep):
    mf = out / "_manifest" / f"{version}.json"
    want_lib = only in (None, "libraries")
    want_and = only in (None, "android")
    lib_zip = out / "libraries" / f"{version}.zip"
    and_dir = out / "android" / version
    done = mf.exists() and (not want_lib or lib_zip.exists())
    if done:
        log(f"{version}: already done")
        return version, "skipped"
    srcs = pick_sources(release_info(version))
    work = workroot / version
    work.mkdir(parents=True, exist_ok=True)   # keep earlier downloads for resume
    for stale in ("libs", "android"):
        shutil.rmtree(work / stale, ignore_errors=True)
    info = {"version": version}
    ok = False
    try:
        if want_lib and not lib_zip.exists():
            dec = decide_lib_source(version, out, workroot, sevenz)
            info["libraries_decision"] = dec
            log(f"{version}: libraries from {dec['source']} player")
            info["libraries_folder"], info["libraries_files"] = build_libraries(
                sevenz, srcs, dec["source"], work, lib_zip, info)
            shutil.rmtree(work / "libs", ignore_errors=True)
        if want_and:
            log(f"{version}: android module")
            try:
                inst = module_archive(sevenz, srcs, "android", work, info)
                info["android_abis"] = build_android(sevenz, inst, work, and_dir)
            except NoAndroid as e:      # not fatal: libraries are still useful
                info["android_abis"] = {}
                info["android_note"] = str(e)
                log(f"  {version}: no android output: {e}")
            shutil.rmtree(work / "android", ignore_errors=True)
        outs = list(lib_zip.parent.glob(lib_zip.name)) + list(and_dir.glob("*.zip"))
        info["sha256"] = {str(p.relative_to(out)).replace("\\", "/"): sha256(p) for p in outs}
        mf.parent.mkdir(parents=True, exist_ok=True)
        mf.write_text(json.dumps(info, indent=2))
        log(f"{version}: OK")
        ok = True
        return version, "ok"
    finally:
        # only discard downloads after success; on failure they are kept so a
        # rerun resumes instead of re-downloading
        if ok and not keep:
            shutil.rmtree(work, ignore_errors=True)




# --------------------------------------------------------------------- probe --
def fetch_bytes(url):
    try:
        with urllib.request.urlopen(urllib.request.Request(url, headers=UA), timeout=300) as r:
            return r.read()
    except urllib.error.HTTPError as e:
        if e.code == 404:
            return None
        raise


def aggregate(cands, wanted, abi=None):
    """cands: [(dir, basename, sha)], wanted: {basename: sha}.
    Returns (per-dir match counts, names no candidate matched)."""
    per_dir, matched = {}, set()
    for d, name, h in cands:
        if abi and f"/{abi}/" not in f"/{norm(d)}/":
            continue
        if wanted.get(name) == h:
            per_dir[d] = per_dir.get(d, 0) + 1
            matched.add(name)
    return per_dir, sorted(set(wanted) - matched)


def hash_candidates(sevenz, archive, names, dest, want_ext):
    mem = [m for m in members(sevenz, archive)
           if norm(m).rsplit("/", 1)[-1] in names and norm(m).lower().endswith(want_ext)]
    if mem:
        extract(sevenz, archive, mem, dest)
    return [(norm(m).rsplit("/", 1)[0], norm(m).rsplit("/", 1)[-1],
             sha256(dest / Path(*norm(m).split("/")))) for m in mem], len(mem)


def probe(version, out, work, sevenz):
    key = FINAL.sub("", version)
    rel = release_info(version)
    srcs = pick_sources(rel)
    w = work / version
    w.mkdir(parents=True, exist_ok=True)
    an_url = "android" in srcs["WINDOWS"][2] or "android" in srcs.get("MAC_OS", (0, 0, {}))[2]
    w.mkdir(parents=True, exist_ok=True)
    report = []

    def say(*a):
        log(*a)
        report.append(" ".join(str(x) for x in a))

    def show(title, theirs, cands, abi=None):
        wanted = {n.rsplit("/", 1)[-1]: h for n, h in theirs.items()}
        per_dir, miss = aggregate(cands, wanted, abi)
        say(f"PROBE {title}: BepInEx has {len(wanted)} files; "
            f"{len(cands)} same-named candidates in installer")
        for d, c in sorted(per_dir.items(), key=lambda kv: -kv[1])[:5]:
            say(f"   {c}/{len(wanted)} identical from: {d}")
        if miss:
            say(f"   no raw match for {len(miss)}: {', '.join(miss[:10])}{' ...' if len(miss) > 10 else ''}")
        if not per_dir:
            say("   => BepInEx's files are NOT byte-identical to anything in the installer (processed).")

    lib = fetch_bytes(f"{BEPIN_BASE}/libraries/{key}.zip")
    if lib is None:
        say("PROBE libraries: BepInEx has no zip for", key)
    else:
        theirs = zip_hashes(lib)
        names = {n.rsplit("/", 1)[-1] for n in theirs}
        cands = []
        for cand in LIB_CANDIDATES:
            try:
                li, _, _ = lib_archive(sevenz, srcs, cand, w, {})
            except Exception as e:
                say(f"PROBE libraries: {cand} source unavailable: {e}")
                continue
            c1, _ = hash_candidates(sevenz, li, names, w / "probe_ed", ".dll")
            cands += [(f"{cand}:{li.name}:" + d, n, h) for d, n, h in c1]
            shutil.rmtree(w / "probe_ed", ignore_errors=True)
        if os.environ.get("PROBE_EDITOR"):   # the full editor (~2 GB) as well
            ed = editor_archive(sevenz, srcs, w, {})
            c3, _ = hash_candidates(sevenz, ed, names, w / "probe_edfull", ".dll")
            cands += [("editor.bin:" + d, n, h) for d, n, h in c3]
            shutil.rmtree(w / "probe_edfull", ignore_errors=True)
        if an_url:   # player Managed DLLs also live in the Android module
            an = module_archive(sevenz, srcs, "android", w, {})
            c2, _ = hash_candidates(sevenz, an, names, w / "probe_anlib", ".dll")
            cands += [("android.bin:" + d, n, h) for d, n, h in c2]
        show("libraries", theirs, cands)
    if an_url:
        an = module_archive(sevenz, srcs, "android", w, {})
        abis = {}
        for abi in ("arm64-v8a", "armeabi-v7a", "x86", "x86_64", "armv9"):
            b = fetch_bytes(f"{BEPIN_BASE}/android/{key}/{abi}.zip")
            if b is not None:
                abis[abi] = zip_hashes(b)
        names = {n.rsplit("/", 1)[-1] for t in abis.values() for n in t}
        cands, _ = hash_candidates(sevenz, an, names, w / "probe_an", "")
        for abi, theirs in abis.items():
            show(f"android/{abi}", theirs, cands, abi)
    (out / "_verify").mkdir(parents=True, exist_ok=True)
    (out / "_verify" / f"probe_{version}.txt").write_text("\n".join(report) + "\n")
    shutil.rmtree(w / "probe_ed", ignore_errors=True)
    shutil.rmtree(w / "probe_an", ignore_errors=True)
    shutil.rmtree(w / "probe_anlib", ignore_errors=True)
    say(f"report saved: {out / '_verify' / ('probe_' + version + '.txt')}")

# -------------------------------------------------------------------- verify --
def zip_hashes(data_or_path):
    z = zipfile.ZipFile(io.BytesIO(data_or_path) if isinstance(data_or_path, bytes) else data_or_path)
    return {i.filename: hashlib.sha256(z.read(i)).hexdigest() for i in z.infolist() if not i.is_dir()}


def compare(mine, theirs):
    """Compare {name: hash} dicts, layout-agnostic (by basename)."""
    b = lambda d: {n.rsplit("/", 1)[-1]: h for n, h in d.items()}
    m, t = b(mine), b(theirs)
    return {"only_mine": sorted(set(m) - set(t)), "only_bepin": sorted(set(t) - set(m)),
            "different": sorted(n for n in set(m) & set(t) if m[n] != t[n]),
            "identical": sum(1 for n in set(m) & set(t) if m[n] == t[n]),
            "layout_same": sorted(mine) == sorted(theirs)}


def verify(version, out, workroot, sevenz, rebuild=False):
    key = FINAL.sub("", version)
    vout = out / "_verify"
    process_dir = vout / "x"
    if rebuild:   # drop built outputs only; downloaded installers are kept
        shutil.rmtree(process_dir, ignore_errors=True)
    process(version, process_dir, workroot, sevenz, None, True)
    ok = ok_missing = True
    pairs = [(process_dir / "libraries" / f"{version}.zip", f"{BEPIN_BASE}/libraries/{key}.zip")]
    mine_abis = sorted((process_dir / "android" / version).glob("*.zip"))
    pairs += [(p, f"{BEPIN_BASE}/android/{key}/{p.name}") for p in mine_abis]
    for abi in ("arm64-v8a", "armeabi-v7a", "x86", "x86_64", "armv9"):
        if abi not in {p.stem for p in mine_abis} and fetch_bytes(f"{BEPIN_BASE}/android/{key}/{abi}.zip"):
            log(f"VERIFY android/{abi}.zip: BepInEx has it, we produced none")
            ok_missing = False
    for mine, url in pairs:
        try:
            with urllib.request.urlopen(urllib.request.Request(url, headers=UA), timeout=120) as r:
                theirs = zip_hashes(r.read())
        except Exception as e:
            log(f"VERIFY {mine.name}: cannot fetch {url}: {e}")
            ok = False
            continue
        c = compare(zip_hashes(mine), theirs)
        good = not (c["only_mine"] or c["only_bepin"] or c["different"])
        ok &= good
        log(f"VERIFY {mine.parent.name}/{mine.name}: {'MATCH' if good else 'DIFFERS'} "
            f"identical={c['identical']} layout_same={c['layout_same']}")
        for k in ("only_mine", "only_bepin", "different"):
            if c[k]:
                log(f"   {k}: {', '.join(c[k][:12])}{' ...' if len(c[k]) > 12 else ''}")
    ok &= ok_missing
    log("VERIFY RESULT:", "extraction matches BepInEx" if ok else
        "MISMATCH - see lines above; tune the extraction rules before the full run")
    return ok


# ---------------------------------------------------------------------- main --
def read_list(paths):
    out = []
    for p in paths:
        out += [l.strip() for l in Path(p).read_text().splitlines() if l.strip()]
    return list(dict.fromkeys(out))


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("versions", nargs="*")
    ap.add_argument("--list", nargs="*", default=[], help="text files, one version per line")
    ap.add_argument("--out", required=True)
    ap.add_argument("--work", help="scratch dir (default: <out>/_work)")
    ap.add_argument("--jobs", type=int, default=2)
    ap.add_argument("--only", choices=["libraries", "android"])
    ap.add_argument("--keep-installers", action="store_true")
    ap.add_argument("--verify", metavar="VERSION")
    ap.add_argument("--probe", metavar="VERSION", help="find which installer folders BepInEx's files come from")
    ap.add_argument("--rebuild", action="store_true", help="with --verify: rebuild outputs from kept installers")
    a = ap.parse_args()
    out = Path(a.out)
    work = Path(a.work) if a.work else out / "_work"
    sevenz = find_7z()
    if a.probe:
        probe(a.probe, out, work, sevenz)
        return
    if a.verify:
        sys.exit(0 if verify(a.verify, out, work, sevenz, a.rebuild) else 1)
    versions = read_list(a.list) + a.versions
    if not versions:
        ap.error("give versions or --list files")
    log(f"{len(versions)} versions, {a.jobs} parallel")
    failed = []
    with ThreadPoolExecutor(a.jobs) as ex:
        futs = {ex.submit(process, v, out, work, sevenz, a.only, a.keep_installers): v for v in versions}
        for f in as_completed(futs):
            try:
                f.result()
            except Exception as e:
                failed.append(futs[f])
                log(f"{futs[f]}: FAILED: {e}")
    done = sorted(p.stem for p in (out / "_manifest").glob("*.json"))
    (out / "versions.txt").write_text("\n".join(done) + "\n")
    if failed:
        (out / "failed.txt").write_text("\n".join(sorted(failed)) + "\n")
        log(f"{len(failed)} failed -> {out / 'failed.txt'} (rerun with --list to retry)")
        sys.exit(1)
    log("all done")


if __name__ == "__main__":
    main()