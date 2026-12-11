"""Test independent Runtime config and path validation."""

from __future__ import annotations

import importlib.util
import json
import shutil
import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest.mock import patch


REPO = Path(__file__).resolve().parent.parent
VERIFIER_PATH = REPO / "scripts" / "verify_runtime_tree.py"
RUNTIME = REPO / "dist" / "runtime"


def _load_verifier():
    spec = importlib.util.spec_from_file_location("fortweb_runtime_verifier_test", VERIFIER_PATH)
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(module)
    return module


verifier = _load_verifier()


class RuntimeRuntimeVerifierTest(unittest.TestCase):
    def test_compiled_output_rejects_tampering_and_stale_source(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary).resolve()
            source = root / "source"
            runtime = root / "runtime"
            (source / "app").mkdir(parents=True)
            (runtime / "app").mkdir(parents=True)
            shutil.copytree(REPO / "node_modules/typescript", source / "node_modules/typescript")
            shutil.copy2(REPO / "package-lock.json", source / "package-lock.json")
            (source / "tsconfig.build.json").write_text(json.dumps({
                "compilerOptions": {"target": "ES2022", "module": "ESNext", "rootDir": ".", "types": [], "skipLibCheck": True},
                "include": ["app/*.ts"],
            }))
            original = "export const value = 1;\n"
            (source / "app/example.ts").write_text(original)
            (runtime / "app/example.js").write_text(original)
            with patch.object(verifier, "REPO", source):
                self.assertEqual(verifier.verify_compiled_outputs(runtime), 1)
                (runtime / "app/example.js").write_text("throw new Error('tampered');\n")
                with self.assertRaisesRegex(RuntimeError, "compiled runtime file does not match current source"):
                    verifier.verify_compiled_outputs(runtime)
                (runtime / "app/example.js").write_text(original)
                (source / "app/example.ts").write_text("export const value = 2;\n")
                with self.assertRaisesRegex(RuntimeError, "compiled runtime file does not match current source"):
                    verifier.verify_compiled_outputs(runtime)

    def test_accepts_the_exact_packaged_config(self):
        raw = (RUNTIME / "pyscript-ci.toml").read_bytes()
        config = verifier.validate_runtime_config(raw, RUNTIME)
        self.assertEqual(config["interpreter"], "./vendor/pyodide/314.0.5/pyodide.mjs")

    def test_rejects_external_version_override(self):
        raw = (RUNTIME / "pyscript-ci.toml").read_bytes()
        with self.assertRaisesRegex(RuntimeError, "unexpected top-level keys"):
            verifier.validate_runtime_config(
                b'version = "https://example.test/pyodide.mjs"\n' + raw,
                RUNTIME,
            )

    def test_rejects_changed_worker_file_map(self):
        raw = (RUNTIME / "pyscript-ci.toml").read_text()
        changed = raw.replace(
            '"./app/runtime/onboarding.py" = "./onboarding.py"',
            '"https://example.test/onboarding.py" = "./onboarding.py"',
        ).encode()
        with self.assertRaisesRegex(RuntimeError, "worker file map is not exact"):
            verifier.validate_runtime_config(changed, RUNTIME)

    def test_rejects_raw_empty_and_dot_path_components(self):
        for value in ("wheels//x.whl", "wheels/./x.whl"):
            with self.subTest(value=value):
                with self.assertRaises(RuntimeError):
                    verifier.safe_relative(value, "test path")

    @staticmethod
    def _write_fake_wheel(directory: Path, name: str, version: str, requires: list[str]) -> dict:
        filename = f"{name.replace('-', '_')}-{version}-py3-none-any.whl"
        metadata_lines = [
            "Metadata-Version: 2.1",
            f"Name: {name}",
            f"Version: {version}",
            *(f"Requires-Dist: {req}" for req in requires),
            "",
        ]
        with zipfile.ZipFile(directory / filename, "w") as archive:
            archive.writestr(f"{name.replace('-', '_')}-{version}.dist-info/METADATA", "\n".join(metadata_lines))
        return {
            "filename": filename,
            "name": name,
            "normalized_name": name.lower().replace("_", "-"),
            "version": version,
        }

    def test_structural_lmdb_exclusions_derive_and_reject_drift_or_non_lmdb(self):
        with tempfile.TemporaryDirectory() as temporary:
            wheels_dir = Path(temporary) / "wheels"
            wheels_dir.mkdir()
            wheels = [
                self._write_fake_wheel(wheels_dir, "attrs", "26.1.0", []),
                self._write_fake_wheel(wheels_dir, "hio", "0.9.1", ["lmdb>=2.5.0"]),
                self._write_fake_wheel(wheels_dir, "keri", "2.9.0", ["hio>=0.9.0", "lmdb==2.5.1"]),
            ]
            edges, exclusions = verifier.derive_wheel_dependencies(wheels_dir, wheels)
            self.assertEqual(len(edges), 1)
            self.assertEqual(
                exclusions,
                [
                    {"owner": "hio", "requirement": "lmdb>=2.5.0"},
                    {"owner": "keri", "requirement": "lmdb==2.5.1"},
                ],
            )

            with self.assertRaisesRegex(RuntimeError, "non-lmdb dependency exclusion"):
                verifier.validate_dependency_exclusions(
                    [{"owner": "hio", "requirement": "msgpack==1.2.2"}],
                    {row["normalized_name"]: row for row in wheels},
                )

            with self.assertRaisesRegex(RuntimeError, "unexpected LMDB exclusion owner"):
                verifier.validate_dependency_exclusions(
                    [{"owner": "attrs", "requirement": "lmdb==2.5.1"}],
                    {row["normalized_name"]: row for row in wheels},
                )

            # Tamper wheelhouse so attrs declares an lmdb requirement -> rejected.
            bad_wheels = [
                self._write_fake_wheel(wheels_dir, "attrs", "26.1.0", ["lmdb>=1.0"]),
                wheels[1],
                wheels[2],
            ]
            with self.assertRaisesRegex(RuntimeError, "unexpected LMDB exclusion owner: attrs"):
                verifier.derive_wheel_dependencies(wheels_dir, bad_wheels)

            # Tamper wheelhouse so keri misses a non-lmdb dependency -> rejected.
            missing_dep_wheels = [
                self._write_fake_wheel(wheels_dir, "attrs", "26.1.0", []),
                wheels[1],
                self._write_fake_wheel(wheels_dir, "keri", "2.9.0", ["hio>=0.9.0", "lmdb==2.5.1", "msgpack==1.2.2"]),
            ]
            with self.assertRaisesRegex(RuntimeError, "missing active dependency keri: msgpack==1.2.2"):
                verifier.derive_wheel_dependencies(wheels_dir, missing_dep_wheels)

            # Mismatch between wheel Requires-Dist and closure dependency_exclusions -> rejected.
            closure = {
                "wheels": [
                    self._write_fake_wheel(wheels_dir, "attrs", "26.1.0", []),
                    self._write_fake_wheel(wheels_dir, "hio", "0.9.1", ["lmdb>=2.5.0"]),
                    self._write_fake_wheel(wheels_dir, "keri", "2.9.0", ["hio>=0.9.0", "lmdb==2.5.1"]),
                ],
                "dependency_exclusions": [
                    {"owner": "hio", "requirement": "lmdb==2.3.0"},
                    {"owner": "keri", "requirement": "lmdb==2.5.1"},
                ],
            }
            with self.assertRaisesRegex(RuntimeError, "dependency exclusion mismatch"):
                verifier.dependency_report(Path(temporary), closure)

    def test_forbidden_browser_modules_are_rejected(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary).resolve()
            (root / "app").mkdir()
            (root / "app" / "bad.py").write_text("import lmdb\n")
            with self.assertRaisesRegex(RuntimeError, "forbidden browser import lmdb"):
                verifier.verify_no_forbidden_browser_modules(root, {"app/bad.py": {}})
            (root / "app" / "bad.py").write_text("from hio.core.http import clienting\n")
            with self.assertRaisesRegex(RuntimeError, "forbidden browser import hio.core.http"):
                verifier.verify_no_forbidden_browser_modules(root, {"app/bad.py": {}})
            (root / "app" / "bad.py").write_text("import keri.app.httping\n")
            with self.assertRaisesRegex(RuntimeError, "forbidden browser import keri.app.httping"):
                verifier.verify_no_forbidden_browser_modules(root, {"app/bad.py": {}})
            with self.assertRaisesRegex(RuntimeError, "forbidden lmdb artifact"):
                verifier.verify_no_forbidden_browser_modules(root, {"wheels/lmdb-2.3.0-cp314-cp314-wasm32.whl": {}})


if __name__ == "__main__":
    unittest.main()
