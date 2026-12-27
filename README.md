# UnityRuntimeArchive
Supplement repository for [unity.bepinex.dev](https://unity.bepinex.dev), which doesn't contain each final Unity version.

BepInEx keys its files by version **without** the final suffix (`2019.4.41`), so when Unity shipped several finals (`2019.4.41f1`, `2019.4.41f2`) only one of them is hosted. This repo hosts those, plus versions BepInEx lacks entirely, keyed by the **full** version string.

## Downloading

Each version is a release tagged with its full version:

```
https://github.com/LemonLoader/UnityRuntimeArchive/releases/download/<version>/libraries.zip
https://github.com/LemonLoader/UnityRuntimeArchive/releases/download/<version>/android-<abi>.zip
```

| asset | same content as on unity.bepinex.dev |
|---|---|
| `libraries.zip` | `libraries/<key>.zip` (UnityEngine*.dll) |
| `android-<abi>.zip` | `android/<key>/<abi>.zip` (`libunity.so` with symbols) |
| `manifest.json` | download sources and sha256 of the assets |

[`index.json`](index.json) lists every hosted version with its assets and hashes. Suggested lookup: if the full version is in `index.json`, use this repo; otherwise use unity.bepinex.dev with the bare key.

## How the files are made

The files are built the same way unity.bepinex.dev builds its own, and the method was checked byte-for-byte against it on versions from 5.3 to 6000.0:

- **libraries**: every `UnityEngine*.dll` of the 64-bit non-development Mono player. Depending on the version, BepInEx used either the Linux player (`linux64_{withgfx,player}_nondevelopment_mono`) or the Windows player (`win64_nondevelopment_mono`). For versions sharing a key, the builder rebuilds BepInEx's zip to find out which, and uses the same player.
- **android**: `eu-unstrip` of `Variations/il2cpp/Release/Libs/<abi>/libunity.so` with `Symbols/<abi>/libunity.sym.so`. Builds without a symbols file are shipped stripped, as BepInEx does.

Sources are Unity's official installers (Windows installers, or the macOS `.pkg` of the same module for 2020+, whose Windows installers 7-Zip cannot read).

## Updating

A [workflow](.github/workflows/update.yml) runs every 3 days, compares Unity's release API with unity.bepinex.dev and this repo, and builds and releases anything new. It can also be run by hand with a list of versions to rebuild.

Locally (needs Python 3.8+, 7-Zip, elfutils' `eu-unstrip` natively or in WSL, and `gh` with write access):

```
python tools/update.py plan
python tools/update.py build [versions...]
```

Versions that can't be built (for example 5.1.0b3 to 5.1.0f2, which Unity no longer offers for download) are recorded under `skipped` in `index.json`.
