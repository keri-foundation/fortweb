# Fortweb Wallet

Wallet for KERI. This is the universal web wallet based on Python running in the browser (Pyodide WASM).

## Build and run locally

Build and serve a clean checkout with Node.js 20.20.2 and Python 3.12.15.

```bash
npm ci
npm run prepare:runtime
npm run build:runtime
python3 scripts/serve_local.py --runtime-dir dist/runtime --port 8765 --no-open
```

Open [the wallet](http://127.0.0.1:8765/fortweb/app/). Run `npm run typecheck` to check the TypeScript sources.

The prepare command downloads the pinned Pyodide baseline and composes the IPEX wheelhouse. It checks the SHA-256 digest of the manifest and each input. Move an older `build/runtime-source` aside before preparing a different version. The build reads `build/runtime-source/manifest.json` and writes the app and its runtime to `dist/runtime`. Use the [input lock](ci/ipex-runtime-source.json) to review the selected versions and hashes.

## Offline runtime package

FortWeb packages the verified runtime as three products:

```text
fortweb-runtime-0.0.0.zip
fortweb-runtime-0.0.0.zip.sha256
fortweb-release.json
```

The package records the Node.js executable digest. To reproduce the same ZIP, use the same Node.js binary. CI uses the official Linux x64 build. Install the verified Python build dependency in a virtual environment before packaging.

```bash
python3 -m venv .venv
. .venv/bin/activate
python3 -m pip install --no-index --no-deps --find-links build/runtime-source/wheelhouse packaging
npm run package:runtime -- --python python3 --output-dir dist/package
```

The command recompiles the current TypeScript for comparison, verifies every
runtime file, and records source and dependency provenance. Output directories
must be new. Serve an extracted product without source fallback:

```bash
python3 scripts/serve_local.py --runtime-dir /absolute/extracted/fortweb-runtime --port 8765 --no-open
```

Verify an existing product directory with:

```bash
npm run verify:runtime-package -- --product-dir path/to/product
```

The verifier checks the external product set, ZIP structure, manifest,
checksums, file inventory, provenance, and release metadata. A local package
remains unpublished and unattested. Importer success does not prove a mobile
runtime, an iOS archive, an Android APK or AAB, publication, deployment,
release, or shipping.

See [the package contract](docs/runtime-package-contract.md),
[the Pyodide 314 wheel and runtime build](docs/pyodide-314-wheel-build.md), and
[the source and consumer lineage](docs/runtime-package-lineage.md).

## Browser smoke tests

FortWeb now has a validation-first browser smoke harness using Playwright.

The smoke suite stays aligned with the current FortWeb runtime posture:

- it serves the app through `python3 scripts/serve_local.py`
- it keeps the browser entrypoint at `app/index.html`
- it checks one real app boot path plus deterministic fixture routes
- it does not introduce a bundler-first test runtime

From the `fortweb` repo:

```bash
npm run test:e2e
```

This command runs only the application smoke suite through `serve_local.py`.
The runtime canary, lifecycle, and source-wheelhouse suites use
`playwright.runtime.config.ts`. They require the matching
`serve_runtime_browser.py` mode and explicit runtime, inventory, source, and
evidence paths. The runtime workflow shows the complete CI invocation for each
suite.

The two-wallet test uses Git, curl, tar, uv 0.13.4, and the native libsodium library. On Ubuntu, install `libsodium-dev`. On macOS, install `libsodium` with Homebrew. After building the runtime, install Chromium and run the test.

```bash
npx playwright install --only-shell chromium
npm run test:e2e:two-wallets
```

The test requests a credential, approves issuance, accepts the grant, and checks the credential ID in both wallets after both browser processes restart. It also declines a second grant. To use a running KF stack, set `FORTWEB_LIVE_BOOT_URL` and run `npm run test:e2e:prepared-runtime -- --grep @two-wallet-acceptance`.

For a manual exchange with Locksmith, open the FortWeb holder's local identifier and expand **Delivery settings** to provision its mailbox or copy its published OOBI. Add each wallet's mailbox OOBI to **Remote Identifiers** in the other wallet before sending. Import the same issuer-signature credential schema in both wallets. In FortWeb, open **Credentials → Received Credentials → Request credential…** to start the exchange with the Locksmith issuer.

Current smoke coverage:

- app boot through `/fortweb/app/`
- fixture index route
- populated identifiers fixture
- hosted witnesses fixture

The fixture routes remain the most stable UI validation surface because they render deterministic states without depending on live wallet data.

Current scope:

- `app/runtime/messages.ts` -> emits `app/runtime/messages.js`
- `app/runtime/method-catalog.ts` -> emits `app/runtime/method-catalog.js`
- `app/runtime/logger.ts` -> emits `app/runtime/logger.js`
- `app/runtime/bridge.ts` -> emits `app/runtime/bridge.js`
- `app/app/router.ts` -> emits `app/app/router.js`
- `app/app/session.ts` -> emits `app/app/session.js`

The current conversion slice stays intentionally narrow so FortWeb can replace JavaScript source files with TypeScript without forcing a bundler-first rewrite across the whole app.
