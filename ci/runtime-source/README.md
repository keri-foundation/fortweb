# Credential runtime inputs

Use the [runtime profile](../ipex-runtime-source.json) to check each wheel name, byte count and SHA-256 digest. The profile also pins the public FortWeb baseline archive and the six wheel downloads from PyPI. The composer verifies every file in the completed runtime source tree.

| Stored wheel | Source | License in the wheel |
| --- | --- | --- |
| blake3 | BLAKE3 1.0.9, compiled for WASM | CC0-1.0 or Apache-2.0 |
| cbor2 | cbor2 6.1.4, compiled for WASM | MIT |
| cryptography | cryptography 50.0.1 linked with OpenSSL 3.5.9 | Apache-2.0 or BSD-3-Clause |
| hio | hio 0.7.21 source distribution | Apache-2.0 |
| keri | KeriPy 2.1.0.dev1 with the included browser storage changes | Apache-2.0 |
| msgpack | msgpack 1.2.2 pure Python build | Apache-2.0 |
| pysodium | pysodium 0.7.18 with libsodium 1.0.22 for WASM | BSD, ISC for libsodium |

The dependency wheels preserve the upstream build outputs and their license files in each wheel's `.dist-info/licenses` directory. The OpenSSL license for the statically linked library is included here. The upstream recipe and requirements identify source distributions, digests and build options. [Build recipe](https://github.com/WebOfTrust/keripy/blob/4e96a6d4456ef501a6b803e4ab24a2fd92ec5c8e/tests/wasm/build-dependencies.sh) · [Pinned dependency inputs](https://github.com/WebOfTrust/keripy/blob/4e96a6d4456ef501a6b803e4ab24a2fd92ec5c8e/tests/wasm/requirements.txt) · [OpenSSL license](OpenSSL-LICENSE.txt)

To audit the KeriPy wheel, use a clean checkout of commit `154ea2927e90dfdfb19b70478f4801dd27e06475` and apply the included patch. Compare the files under `src/keri/` with the `keri/` members of the wheel. The patch includes the existing browser registry store support and the upgrade for older browser vaults. [KeriPy source](https://github.com/WebOfTrust/keripy/commit/154ea2927e90dfdfb19b70478f4801dd27e06475) · [Browser source patch](keripy-credential-runtime.patch)
