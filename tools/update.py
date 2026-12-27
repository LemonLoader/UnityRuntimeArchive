#!/usr/bin/env python3
"""Keep UnityRuntimeArchive in sync with Unity's releases.

Hosts what unity.bepinex.dev cannot serve unambiguously: versions it lacks, and
versions whose final builds (f1/f2/...) collide on one BepInEx key. Each version
becomes one GitHub release tagged with the full version string:

    libraries.zip            UnityEngine*.dll (same content as BepInEx's libraries/<key>.zip)
    android-<abi>.zip        libunity.so with symbols (same as BepInEx's android/<key>/<abi>.zip)
    manifest.json            sources, decisions and sha256 of the assets

index.json (repo root) lists every hosted version and the versions checked and
skipped for a permanent reason (no downloads, no IL2CPP Android player).

Commands:
    python tools/update.py plan                     list versions that need hosting
    python tools/update.py build [--max N] [V ...]  build + release them, update index.json
    python tools/update.py publish --out DIR V ...  release versions already built in DIR
Needs: 7-Zip, elfutils (eu-unstrip), GitHub CLI `gh` authenticated with write access.
"""
import argparse, json, os, shutil, subprocess, sys, tempfile, urllib.parse
from collections import defaultdict
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import unity_archive as ua  # noqa: E402

ROOT = Path(__file__).resolve().parent.parent
INDEX = ROOT / "index.json"
REPO = os.environ.get("ARCHIVE_REPO", "LemonLoader/UnityRuntimeArchive")
FINAL = ua.FINAL


def load_index():
    if INDEX.exists():
        return json.loads(INDEX.read_text())
    return {"versions": {}, "skipped": {}}


def save_index(idx):
    idx["versions"] = dict(sorted(idx["versions"].items(), key=lambda kv: vkey(kv[0])))
    idx["skipped"] = dict(sorted(idx["skipped"].items(), key=lambda kv: vkey(kv[0])))
    INDEX.write_text(json.dumps(idx, indent=2) + "\n")


def vkey(v):
    import re
    return [int(x) if x.isdigit() else x for x in re.split(r"(\d+)", v)]


# ------------------------------------------------------------------ planning --
def api_releases():
    out, offset = [], 0
    while True:
        q = urllib.parse.urlencode({"limit": 25, "offset": offset})
        d = ua.http_json(f"{ua.API}?{q}")
        out += d.get("results", [])
        offset += 25
        if offset >= d.get("total", 0) or not d.get("results"):
            return out


def bep_listing(path):
    import re
    html = ua.fetch_bytes(f"{ua.BEPIN_BASE}/{path}/").decode("utf-8", "replace")
    names = {urllib.parse.unquote(h).strip("./").rstrip("/")
             for h in re.findall(r'href="(\./[^"]+)"', html)}
    names = {n[:-4] if n.endswith(".zip") else n for n in names}
    if len(names) < 500:
        raise RuntimeError(f"BepInEx /{path}/ listing parsed only {len(names)} entries")
    return names


def has_android(rel):
    return any(str(m.get("id", "")).lower() == "android"
               for d in rel.get("downloads", []) for m in d.get("modules", []))


def plan():
    """[(version, {"libraries": bool, "android": bool})] that need hosting."""
    idx = load_index()
    rels = api_releases()
    libs, andr = bep_listing("libraries"), bep_listing("android")
    groups = defaultdict(list)
    for r in rels:
        groups[FINAL.sub("", r["version"])].append(r["version"])
    todo = []
    for r in rels:
        v = r["version"]
        if v in idx["versions"] or v in idx["skipped"]:
            continue
        key = FINAL.sub("", v)
        ambiguous = sum(bool(FINAL.search(x)) for x in groups[key]) > 1
        need_lib = key not in libs or ambiguous
        need_and = has_android(r) and (key not in andr or ambiguous)
        if need_lib or need_and:
            todo.append((v, {"libraries": need_lib, "android": need_and,
                             "downloads": bool(r.get("downloads"))}))
    return sorted(todo, key=lambda t: vkey(t[0]))


# ----------------------------------------------------------------- releasing --
def gh(*args, check=True):
    r = subprocess.run(["gh", *args], capture_output=True, text=True)
    if check and r.returncode != 0:
        raise RuntimeError(f"gh {' '.join(args[:3])} failed: {r.stderr.strip()[-500:]}")
    return r


def release_notes(v, mf):
    lines = [f"Unity {v} runtime files for LemonLoader.", ""]
    dec = mf.get("libraries_decision")
    if dec:
        src = {"linux": "Linux Mono player", "windows": "Windows Mono player"}[dec["source"]]
        lines.append(f"- libraries: {mf.get('libraries_files')} UnityEngine assemblies from the {src}"
                     + (f" (same source BepInEx used for its `{FINAL.sub('', v)}` key)" if dec.get("verified")
                        else " (BepInEx has no build of this key to compare with)"))
    abis = mf.get("android_abis") or {}
    if abis:
        lines.append("- android: libunity.so (IL2CPP Release" +
                     (", symbols merged" if any(x == "unstripped" for x in abis.values()) else "") +
                     f") for {', '.join(sorted(abis))}")
    elif mf.get("android_note"):
        lines.append(f"- android: none ({mf['android_note']})")
    return "\n".join(lines)


def publish(v, out, idx):
    """Create/refresh release `v` from build outputs in `out`; update idx."""
    mf_path = out / "_manifest" / f"{v}.json"
    mf = json.loads(mf_path.read_text())
    assets = {}
    lib = out / "libraries" / f"{v}.zip"
    if lib.exists():
        assets["libraries.zip"] = lib
    for z in sorted((out / "android" / v).glob("*.zip")):
        assets[f"android-{z.stem}.zip"] = z
    if not assets:
        raise RuntimeError(f"{v}: nothing to publish")
    shas = {name: ua.sha256(p) for name, p in assets.items()}
    with tempfile.TemporaryDirectory() as td:
        staged = []
        for name, p in assets.items():
            dst = Path(td) / name
            shutil.copyfile(p, dst)
            staged.append(str(dst))
        man = Path(td) / "manifest.json"
        man.write_text(json.dumps({**mf, "assets": shas}, indent=2))
        staged.append(str(man))
        if gh("release", "view", v, "-R", REPO, check=False).returncode == 0:
            gh("release", "upload", v, *staged, "--clobber", "-R", REPO)
        else:
            gh("release", "create", v, *staged, "-R", REPO, "--title", v,
               "--notes", release_notes(v, mf), "--latest=false")
    dec = mf.get("libraries_decision") or {}
    idx["versions"][v] = {
        "libraries": "libraries.zip" in assets,
        "android": sorted(n[len("android-"):-4] for n in assets if n.startswith("android-")),
        "libraries_source": dec.get("source"),
        "verified_against_bepinex": dec.get("verified"),
        "sha256": shas,
    }
    idx["skipped"].pop(v, None)
    ua.log(f"{v}: released ({', '.join(assets)})")


# --------------------------------------------------------------------- build --
def build(versions, max_n, keep_outputs=False):
    idx = load_index()
    sevenz = ua.find_7z()
    out = ROOT / "_build"
    work = out / "_work"
    planned = dict(plan()) if not versions else {v: {"libraries": True, "android": True, "downloads": True}
                                                for v in versions}
    todo = list(planned.items())[:max_n] if max_n else list(planned.items())
    ua.log(f"{len(planned)} versions need hosting; building {len(todo)}")
    failed = []
    for v, need in todo:
        if not need.get("downloads", True):
            idx["skipped"][v] = "Unity release API lists no downloads"
            save_index(idx)
            continue
        try:
            ua.process(v, out, work, sevenz, None, False)
            mf = json.loads((out / "_manifest" / f"{v}.json").read_text())
            if not need["libraries"] and not mf.get("android_abis"):
                # only Android was missing, and this version has no IL2CPP player
                idx["skipped"][v] = f"no IL2CPP Android player ({mf.get('android_note', '')})"
            else:
                publish(v, out, idx)
        except Exception as e:
            ua.log(f"{v}: FAILED: {e}")
            failed.append(v)
        finally:
            if not keep_outputs:      # keep the runner's disk small
                (out / "libraries" / f"{v}.zip").unlink(missing_ok=True)
                shutil.rmtree(out / "android" / v, ignore_errors=True)
            save_index(idx)
    if failed:
        ua.log(f"failed: {' '.join(failed)}")
        return 1
    return 0


def main():
    ap = argparse.ArgumentParser()
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("plan")
    b = sub.add_parser("build")
    b.add_argument("versions", nargs="*")
    b.add_argument("--max", type=int, default=0)
    p = sub.add_parser("publish")
    p.add_argument("--out", required=True)
    p.add_argument("versions", nargs="+")
    a = ap.parse_args()
    if a.cmd == "plan":
        for v, need in plan():
            print(v, " ".join(k for k, x in need.items() if x and k != "downloads"),
                  "" if need["downloads"] else "(no downloads)")
    elif a.cmd == "build":
        sys.exit(build(a.versions, a.max))
    else:
        idx, rc = load_index(), 0
        for v in a.versions:
            try:
                publish(v, Path(a.out), idx)
            except Exception as e:
                ua.log(f"{v}: FAILED: {e}")
                rc = 1
            save_index(idx)
        sys.exit(rc)


if __name__ == "__main__":
    main()
