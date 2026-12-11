import assert from 'node:assert/strict';
import test from 'node:test';

import {
    canonicalJson,
    DEFAULT_PACKAGE_VERSION,
    generateManifest,
    packageVersionFromTag,
    validateFileRows,
    validatePackagePath,
    validatePackageVersion,
    zipBasenameForVersion,
} from './runtime-package-manifest.mjs';
import { serializeRuntimeRequirements } from './generate-runtime-requirements.mjs';
import { provenance } from './test-runtime-product.mjs';

test('canonical JSON sorts object keys and retains array order', () => {
    assert.equal(canonicalJson({ z: 1, a: [{ y: 2, x: 1 }] }), '{"a":[{"x":1,"y":2}],"z":1}\n');
});

test('frozen v2 requirements separate bundled runtime assets from HTTPS wallet data', () => {
    const value = serializeRuntimeRequirements();
    assert.equal(Buffer.byteLength(value), 1930);
    const requirements = JSON.parse(value);
    assert.equal(requirements.schema, 'fort.runtime-requirements.v2');
    assert.equal(requirements.version, 2);
    assert.equal(requirements.capabilities.bundled_assets_only.required, true);
    assert.equal(requirements.capabilities.remote_runtime_acquisition_prohibition.required, true);
    assert.equal(requirements.capabilities.wallet_service_https.required, true);
    assert.equal(Object.hasOwn(requirements.capabilities, 'remote_network_prohibition'), false);
    assert(requirements.forbidden_behaviors.includes('remote_runtime_acquisition'));
    assert(requirements.forbidden_behaviors.includes('cleartext_wallet_service_traffic'));
    assert.equal(requirements.forbidden_behaviors.includes('network_fetch'), false);
    assert.equal(requirements.forbidden_behaviors.includes('localhost_or_loopback_origin'), false);
});

test('file rows require strict byte order and case-fold uniqueness', () => {
    const digest = '0'.repeat(64);
    assert.deepEqual([...validateFileRows([
        { path: 'a', sha256: digest, bytes: 0 },
        { path: 'b', sha256: digest, bytes: 1 },
    ], 2)], ['a', 'b']);
    assert.throws(() => validateFileRows([
        { path: 'A', sha256: digest, bytes: 0 },
        { path: 'a', sha256: digest, bytes: 0 },
    ], 2), /Duplicate or case-fold/);
});

test('manifest rows reserve metadata names case-insensitively', () => {
    const rows = Array.from({ length: 160 }, (_, index) => ({
        bytes: 0,
        path: `payload/${String(index).padStart(3, '0')}`,
        sha256: '0'.repeat(64),
    }));
    rows[0].path = 'Manifest.json';
    rows.sort((left, right) => Buffer.compare(Buffer.from(left.path), Buffer.from(right.path)));
    assert.throws(() => validateFileRows(rows, 160), /Reserved package metadata/);
});

test('package paths reject traversal, percent escapes, and empty components', () => {
    for (const value of ['../x', '/x', 'a\\b', 'a/%2e%2e/b', 'a//b', 'a/./b', 'a/../b']) {
        assert.throws(() => validatePackagePath(value), /path/i, value);
    }
});

test('manifest source commit must match provenance', () => {
    const files = Array.from({ length: 160 }, (_, index) => ({
        bytes: 0,
        path: `payload/${String(index).padStart(3, '0')}`,
        sha256: '0'.repeat(64),
    }));
    files[0].path = 'app/index.html';
    files[1].path = 'contracts/runtime-requirements.json';
    files.sort((left, right) => Buffer.compare(Buffer.from(left.path), Buffer.from(right.path)));
    const provenance = { source: { fortweb_commit_sha: '1'.repeat(40) } };
    assert.throws(
        () => generateManifest({ files, provenance, fortwebCommitSha: '2'.repeat(40), packageVersion: DEFAULT_PACKAGE_VERSION }),
        /does not match provenance/,
    );
});

test('package version is a validated producer input rather than a fixed constant', () => {
    assert.equal(validatePackageVersion('1.2.3'), '1.2.3');
    assert.equal(validatePackageVersion('1.2.3-rc.1'), '1.2.3-rc.1');
    assert.equal(packageVersionFromTag('v1.2.3'), '1.2.3');
    assert.equal(zipBasenameForVersion('1.2.3'), 'fortweb-runtime-1.2.3.zip');
    assert.notEqual(zipBasenameForVersion('1.2.3'), zipBasenameForVersion('1.2.4'));
    for (const value of ['', 'v1.2.3', '1.2', '1.2.3.4', '1.2.3 ', ' 1.2.3', '1.2.3/../x', '1.2.3;x', 'latest', 'a'.repeat(80)]) {
        assert.throws(() => validatePackageVersion(value), /version/i, value);
    }
    assert.throws(() => packageVersionFromTag('1.2.3'), /start with/);
    assert.throws(() => packageVersionFromTag('vlatest'), /version/i);
});

test('manifest rejects provenance wheel entries that do not match manifest.files', () => {
    const packageProvenance = provenance();
    const files = [
        { path: 'app/index.html', bytes: 3, sha256: '1'.repeat(64) },
        { path: 'contracts/runtime-requirements.json', bytes: 3, sha256: '1'.repeat(64) },
        ...Object.values(packageProvenance.packages)
            .filter((entry) => entry.wheel_filename)
            .map((entry) => ({ path: `wheels/${entry.wheel_filename}`, bytes: 10, sha256: entry.wheel_sha256 })),
    ].sort((left, right) => Buffer.compare(Buffer.from(left.path), Buffer.from(right.path)));
    const fortwebCommitSha = packageProvenance.source.fortweb_commit_sha;

    const valid = generateManifest({
        files,
        provenance: packageProvenance,
        fortwebCommitSha,
        packageVersion: DEFAULT_PACKAGE_VERSION,
    });
    assert.equal(valid.package_name, 'fortweb-runtime');

    const badDigest = structuredClone(packageProvenance);
    badDigest.packages.hio.wheel_sha256 = '2'.repeat(64);
    assert.throws(
        () => generateManifest({ files, provenance: badDigest, fortwebCommitSha, packageVersion: DEFAULT_PACKAGE_VERSION }),
        /Provenance package hio wheel does not match manifest files/,
    );

    const missingWheel = files.filter((row) => row.path !== `wheels/${packageProvenance.packages.keripy.wheel_filename}`);
    assert.throws(
        () => generateManifest({ files: missingWheel, provenance: packageProvenance, fortwebCommitSha, packageVersion: DEFAULT_PACKAGE_VERSION }),
        /Provenance package keripy wheel does not match manifest files/,
    );
});
