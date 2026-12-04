import assert from 'node:assert/strict';
import { test } from 'node:test';
import { readFileSync } from 'node:fs';
import path from 'node:path';
import { spawnSync } from 'node:child_process';
import { fileURLToPath } from 'node:url';

const PROJECT_DIR = path.resolve(path.dirname(fileURLToPath(import.meta.url)), '..');
const PYTHON = process.env.FORTWEB_PYTHON ?? 'python3';
const VERIFIER = path.join(PROJECT_DIR, 'scripts/verify_runtime_tree.py');
const RUNTIME = path.resolve(process.env.FORTWEB_RUNTIME_DIR ?? path.join(PROJECT_DIR, 'dist/runtime'));

test('independent artifact verifier proves the complete active dependency closure', () => {
    const result = spawnSync(PYTHON, [VERIFIER, '--runtime-dir', RUNTIME], {
        cwd: PROJECT_DIR,
        encoding: 'utf8',
    });
    assert.equal(result.status, 0, result.stderr);
    const report = JSON.parse(result.stdout);
    assert.equal(report.ok, true);
    assert.equal(report.wheel_count, 34);
    assert.equal(report.dependency_edge_count, 43);
    const closure = JSON.parse(readFileSync(path.join(RUNTIME, 'runtime-closure.json'), 'utf8'));
    assert.equal(closure.wheels.some((row) => row.normalized_name === 'lmdb'), false);
    assert.deepEqual(report.dependency_exclusions, closure.dependency_exclusions);
    assert.deepEqual(report.dependency_exclusions.map((row) => row.owner), ['hio', 'keri']);
    for (const row of report.dependency_exclusions) {
        assert.match(row.requirement, /^lmdb(?:\s|$|[(=<>!~;])/i);
    }
});

test('packaged loader enforces exact installed distributions and typed exclusions', () => {
    const loader = readFileSync(path.join(RUNTIME, 'app/runtime/runtime_packages.py'), 'utf8');
    assert.match(loader, /installed distribution mismatch/);
    assert.match(loader, /dependency version mismatch/);
    assert.match(loader, /LMDB exclusion set mismatch/);
    assert.match(loader, /package manifest dependency exclusions mismatch/);
    assert.doesNotMatch(loader, /package-name resolution|micropip\.install/);
});
