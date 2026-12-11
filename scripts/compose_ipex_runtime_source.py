#!/usr/bin/env python3
"""Acquire the pinned Pyodide credential runtime source used by FortWeb."""

import argparse
import errno
import io
import json
import os
import re
import shutil
import tempfile
import urllib.request
import zipfile
from email.parser import BytesParser
from pathlib import Path

from acquire_runtime_source import REPO, AcquisitionError, acquire, require_https_url, verify_source_tree
from build_runtime_source import archive_runtime_source, canonical, digest

PROFILE = REPO / "ci" / "ipex-runtime-source.json"
INPUTS = REPO / "ci" / "runtime-source"


def read_wheel(spec):
    filename = spec["filename"]
    if filename != Path(filename).name or not filename.endswith(".whl"):
        raise ValueError(f"Invalid wheel filename {filename}")
    if url := spec.get("url"):
        with urllib.request.urlopen(require_https_url(url), timeout=60) as response:
            require_https_url(response.geturl())
            data = response.read(spec["bytes"] + 1)
    else:
        data = (INPUTS / "wheels" / filename).read_bytes()
    if len(data) != spec["bytes"] or digest(data) != spec["sha256"]:
        raise ValueError(f"Wheel does not match the reviewed input: {filename}")
    return data


def wheel_record(filename, data, origin):
    with zipfile.ZipFile(io.BytesIO(data)) as wheel:
        files = wheel.namelist()
        def metadata(name):
            member, = [f for f in files if f.count("/") == 1 and f.endswith(f".dist-info/{name}")]
            return BytesParser().parsebytes(wheel.read(member))
        meta, info = metadata("METADATA"), metadata("WHEEL")
        native = [f for f in files if f.endswith((".so", ".wasm", ".a", ".dylib", ".dll", ".pyd"))]
    return {
        "filename": filename, "bytes": len(data), "sha256": digest(data), "origin": origin,
        "name": meta["Name"], "normalized_name": re.sub(r"[-_.]+", "-", meta["Name"]).lower(),
        "version": meta["Version"], "requires_python": meta["Requires-Python"],
        "requires_dist": meta.get_all("Requires-Dist", []), "native_members": native,
        "root_is_purelib": info["Root-Is-Purelib"], "tags": info.get_all("Tag", []),
    }


def replace_wheels(root, manifest, profile):
    files = {entry["path"]: entry for entry in manifest["files"]}
    packages = manifest["package_provenance"]["packages"]
    workflow = profile["workflow_origin"]
    for previous in manifest["wheels"]:
        name = previous["normalized_name"]
        spec = profile["wheels"].get(name)
        if spec is None:
            continue
        origin = profile["keripy_patch"] if name == "keri" else workflow
        data = read_wheel(spec)
        new = wheel_record(spec["filename"], data, origin)
        if new["normalized_name"] != name:
            raise ValueError(f"Wheel metadata must identify {name}")
        old_path = "wheelhouse/" + previous["filename"]
        new_path = "wheelhouse/" + new["filename"]
        index = manifest["install_order"].index(previous["filename"])
        manifest["install_order"][index] = new["filename"]
        (root / old_path).unlink()
        (root / new_path).write_bytes(data)
        del files[old_path]
        files[new_path] = {"path": new_path, "bytes": new["bytes"], "sha256": new["sha256"]}
        new["import_name"] = previous["import_name"]
        previous.clear()
        previous.update(new)
        key = "keripy" if name == "keri" else name
        packages[key] = {"version": new["version"], "wheel_filename": new["filename"],
                         "wheel_sha256": new["sha256"], "origin": origin}
    packages["openssl"] = {**profile["openssl"], "origin": workflow}
    manifest["files"] = sorted(files.values(), key=lambda entry: entry["path"])
    del manifest["source_build"]
    manifest["source_composition"] = {
        "baseline_manifest_sha256": profile["baseline"]["manifest_sha256"],
        **workflow, "local_keripy_patch": profile["keripy_patch"],
    }


def compose(output, baseline=None):
    profile = json.loads(PROFILE.read_text())
    expected = profile["manifest_sha256"]
    if digest((INPUTS / "keripy-credential-runtime.patch").read_bytes()) != profile["keripy_patch"]["source_patch_sha256"]:
        raise ValueError("KeriPy source patch does not match the reviewed wheel provenance")
    output = output.resolve()
    if REPO not in output.parents:
        raise ValueError("Runtime source output must be a directory inside this repository")
    if output.exists():
        return verify_source_tree(output, expected)
    output.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=output.parent, prefix=".ipex-source-") as temporary:
        candidate = Path(temporary) / "payload"
        base = profile["baseline"]
        if baseline is None:
            acquire(base["url"], base["archive_sha256"], candidate, base["manifest_sha256"])
        else:
            verify_source_tree(baseline, base["manifest_sha256"])
            shutil.copytree(baseline, candidate)
        source = candidate / "manifest.json"
        manifest = json.loads(source.read_bytes())
        replace_wheels(candidate, manifest, profile)
        source.write_bytes(canonical(manifest))
        verify_source_tree(candidate, expected)
        try:
            os.rename(candidate, output)
        except OSError as error:
            if error.errno not in (errno.EEXIST, errno.ENOTEMPTY):
                raise
            return verify_source_tree(output, expected)
    return output / "manifest.json"


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, default=REPO / "build" / "runtime-source")
    parser.add_argument("--baseline", type=Path, help="Reuse an extracted and verified public baseline.")
    parser.add_argument("--archive-output", type=Path)
    args = parser.parse_args()
    try:
        manifest = compose(args.output, args.baseline)
        if args.archive_output:
            archive_runtime_source(manifest.parent, args.archive_output)
    except (AcquisitionError, OSError, ValueError, zipfile.BadZipFile) as error:
        parser.error(str(error))
    print(f"{digest(manifest.read_bytes())}  {manifest}")


if __name__ == "__main__":
    main()
