"""Test vault lifecycle, settings, and identifier boundaries."""

from __future__ import annotations

import asyncio
import importlib.util
import sys
import types
import unittest
from pathlib import Path
from types import SimpleNamespace


REPO = Path(__file__).resolve().parent.parent
MODULE_PATH = REPO / "app" / "runtime" / "vaulting.py"
WORKER_PATH = REPO / "app" / "runtime" / "wallet-worker.py"


def _load_module():
    spec = importlib.util.spec_from_file_location("fortweb_vaulting_test", MODULE_PATH)
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(module)
    return module


class VaultlessSettingsTest(unittest.TestCase):
    def setUp(self):
        self.vaulting = _load_module()
        self.calls = []

        def fail(name):
            def called(*_args, **_kwargs):
                self.calls.append(name)
                self.fail(f"vaultless settings called {name}")

            return called

        self.vaulting.configure_runtime(
            ensure_runtime_packages=fail("ensure_runtime_packages"),
            load_modules=fail("load_modules"),
            clienter_factory=fail("clienter_factory"),
            storage_opener=fail("storage_opener"),
            wallet_storage_prefix="fortweb-vault-",
            registry_name="fortweb-vault-registry-v2",
            legacy_registry_name="fortweb-vault-registry",
            legacy_registry_store="vaults.",
            default_settings={"tempDatastore": False, "keyTier": "low"},
            kf_state_subdb="kfst.",
        )
        self.vaulting._open_registry = fail("_open_registry")
        self.vaulting._read_legacy_records = fail("_read_legacy_records")
        self.vaulting.load_modules = fail("load_modules")
        self.vaulting._build_vault_state = fail("build_vault_state")
        self.vaulting._STATE = None

    def assert_vaultless_defaults(self, params):
        result = asyncio.run(self.vaulting.dispatch("settings.get", params))
        self.assertEqual(
            result,
            {
                "settings": {
                    "tempDatastore": False,
                    "keyTier": "low",
                    "runtimeStatus": "Browser vault worker open over WebBaser and WebKeeper.",
                }
            },
        )
        self.assertEqual(self.calls, [])
        self.assertIsNone(self.vaulting._STATE)

    def test_missing_none_and_blank_vault_id_return_defaults_without_access(self):
        real_require_open_state = self.vaulting.require_open_state
        self.vaulting.require_open_state = self.vaulting._open_registry
        try:
            for params in ({}, {"vaultId": None}, {"vaultId": "  "}):
                with self.subTest(params=params):
                    state = self.vaulting._STATE
                    self.assert_vaultless_defaults(params)
                    self.assertIs(self.vaulting._STATE, state)
        finally:
            self.vaulting.require_open_state = real_require_open_state

    def test_named_closed_vault_returns_locked(self):
        with self.assertRaises(self.vaulting.RuntimeFault) as raised:
            asyncio.run(
                self.vaulting.dispatch("settings.get", {"vaultId": "vault-locked"})
            )

        self.assertEqual(raised.exception.code, "LOCKED")
        self.assertEqual(self.calls, [])
        self.assertIsNone(self.vaulting._STATE)

    def test_matching_open_vault_returns_settings(self):
        self.vaulting._STATE = {"vault": {"id": "vault-open"}}
        result = asyncio.run(
            self.vaulting.dispatch("settings.get", {"vaultId": "vault-open"})
        )
        self.assertEqual(
            result,
            {
                "settings": {
                    "tempDatastore": False,
                    "keyTier": "low",
                    "runtimeStatus": "Browser vault worker open over WebBaser and WebKeeper.",
                }
            },
        )
        self.assertEqual(self.calls, [])


class IdentifierNamespaceTest(unittest.TestCase):
    def test_internal_identifiers_stay_out_of_list_and_detail_after_reopen(self):
        vaulting = _load_module()
        # Reopened habitats do not retain their namespace on the Hab object.
        public = SimpleNamespace(name="kf-onboarding-personal", pre="public")
        internal = SimpleNamespace(name="kf-onboarding-session", pre="internal")
        habitats = {hab.pre: hab for hab in (public, internal)}
        hby = SimpleNamespace(
            prefixes=list(habitats),
            habByPre=habitats.get,
            habByName=lambda name: public if name == public.name else None,
        )
        vaulting._identifier_record = lambda hab: {"aid": hab.pre, "alias": hab.name}

        self.assertEqual(vaulting._list_identifier_records(hby), [
            {"aid": "public", "alias": "kf-onboarding-personal"},
        ])
        self.assertEqual(vaulting._get_identifier_record(hby, "public")["aid"], "public")
        with self.assertRaises(vaulting.RuntimeFault) as raised:
            vaulting._get_identifier_record(hby, "internal")
        self.assertEqual(raised.exception.code, "NOT_FOUND")
        self.assertIs(hby.habByPre("internal"), internal)


class IdentifierOobiTest(unittest.TestCase):
    def identifier(self, witnesses, receipts, urls, *, toad=1):
        vaulting = _load_module()
        aid = "Econtroller"
        event = SimpleNamespace(said="Elatest", preb=aid.encode(), saidb=b"Elatest")
        kever = SimpleNamespace(wits=witnesses, sn=2, serder=event)
        db = SimpleNamespace(
            fullyWitnessed=lambda _event: len(receipts) >= toad,
            wigs=SimpleNamespace(get=lambda keys: receipts if keys == (event.preb, event.saidb) else []),
        )
        hab = SimpleNamespace(
            pre=aid, name="Alice", kever=kever, db=db,
            fetchUrl=lambda eid, scheme: urls.get((eid, scheme)),
        )
        hby = SimpleNamespace(habByPre=lambda _aid: hab, habByName=lambda _alias: hab)
        return vaulting._get_identifier_record(hby, aid)

    def test_share_link_uses_receipted_current_witness_and_https(self):
        record = self.identifier(
            ["Bpending", "Bcurrent"],
            [SimpleNamespace(index=1)],
            {
                ("Bpending", "https"): "https://pending.test",
                ("Bcurrent", "http"): "http://current.test:5642",
                ("Bcurrent", "https"): "https://current.test/",
                ("Bretired", "https"): "https://retired.test",
            },
        )
        self.assertEqual(record["aid"], "Econtroller")
        self.assertEqual(record["lastEventDigest"], "Elatest")
        self.assertEqual(record["oobi"], "https://current.test/oobi/Econtroller/witness/Bcurrent")

    def test_usable_http_witness_is_fallback_when_https_has_no_public_route(self):
        record = self.identifier(
            ["Bcurrent"], [SimpleNamespace(index=0)],
            {
                ("Bcurrent", "https"): "https://current.test/private",
                ("Bcurrent", "http"): "http://current.test:5642",
            },
        )
        self.assertEqual(record["oobi"], "http://current.test:5642/oobi/Econtroller/witness/Bcurrent")

    def test_unavailable_links_do_not_expose_unwitnessed_or_unsupported_routes(self):
        for witnesses, receipts, urls, toad in (
            ([], [], {}, 0),
            (["Bcurrent"], [], {("Bcurrent", "https"): "https://current.test"}, 1),
            (["Bcurrent", "Bpending"], [SimpleNamespace(index=0)],
             {("Bcurrent", "https"): "https://current.test"}, 2),
            (["Bcurrent"], [SimpleNamespace(index=0)], {}, 1),
            (["Bcurrent"], [SimpleNamespace(index=0)],
             {("Bcurrent", "https"): "https://user:secret@current.test/?token=private",
              ("Bcurrent", "http"): "tcp://current.test"}, 1),
        ):
            with self.subTest(witnesses=witnesses, urls=urls, toad=toad):
                self.assertEqual(self.identifier(witnesses, receipts, urls, toad=toad)["oobi"], "")


class VaultSetupTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.vaulting = _load_module()

        class Store:
            SubDbNames = []

            def __init__(self):
                self.opened = False
                self.records = {"saved": "vault data"}
                self.gbls = {}
                self.open_error = None
                self.close_error = None

            async def reopen(self, **_kwargs):
                self.opened = True
                if self.open_error is not None:
                    raise self.open_error

            async def aclose(self, *, clear=False):
                if self.close_error is not None:
                    raise self.close_error
                if clear:
                    self.records.clear()
                self.opened = False

        self.keeper = Store()
        self.baser = Store()
        self.cf = self.vaulting.NullConfiger()
        self.vaulting.NullConfiger = lambda: self.cf
        self.setup_error = None

        def habery(**kwargs):
            if self.setup_error is not None:
                raise self.setup_error
            return SimpleNamespace(**kwargs)

        async def ensure_runtime_packages():
            pass

        modules = {
            "webkeeping": SimpleNamespace(WebKeeper=lambda **_kwargs: self.keeper),
            "webbasing": SimpleNamespace(WebBaser=lambda **_kwargs: self.baser),
            "habbing": SimpleNamespace(Habery=habery),
        }
        self.vaulting._CONFIG.update(
            ensure_runtime_packages=ensure_runtime_packages,
            load_modules=lambda: modules,
            storage_opener=None,
            kf_state_subdb="kfst.",
        )
        self.record = {"id": "vault-test", "storageName": "test"}

    async def test_setup_keeps_stores_open_for_the_returned_habery(self):
        state = await self.vaulting._build_vault_state(self.record)
        self.assertIs(state["hby"].ks, self.keeper)
        self.assertIs(state["hby"].db, self.baser)
        self.assertTrue(self.keeper.opened)
        self.assertTrue(self.baser.opened)
        self.assertTrue(self.cf.opened)

    async def test_open_and_setup_failures_close_stores_without_clearing(self):
        for stage in ("keeper", "baser", "habery"):
            with self.subTest(stage=stage):
                self.setUp()
                error = ValueError("vault setup failed")
                if stage == "habery":
                    self.setup_error = error
                else:
                    getattr(self, stage).open_error = error
                with self.assertRaises(ValueError) as raised:
                    await self.vaulting._build_vault_state(self.record)
                self.assertIs(raised.exception, error)
                self.assertFalse(self.keeper.opened)
                self.assertFalse(self.baser.opened)
                self.assertFalse(self.cf.opened)
                for store in (self.keeper, self.baser):
                    self.assertEqual(store.records, {"saved": "vault data"})

    async def test_close_failure_preserves_setup_error_and_closes_other_store(self):
        for failed, other in (("baser", "keeper"), ("keeper", "baser")):
            for failure_type in (RuntimeError, asyncio.CancelledError):
                with self.subTest(store=failed, failure=failure_type):
                    self.setUp()
                    self.setup_error = ValueError("authentication failed")
                    getattr(self, failed).close_error = failure_type("close failed")
                    with self.assertRaises(ValueError) as raised:
                        await self.vaulting._build_vault_state(self.record)
                    self.assertIs(raised.exception, self.setup_error)
                    self.assertFalse(getattr(self, other).opened)
                    self.assertFalse(self.cf.opened)
                    self.assertEqual(len(raised.exception.__notes__), 1)
                    for store in (self.keeper, self.baser):
                        self.assertEqual(store.records, {"saved": "vault data"})

    async def test_cancelled_open_closes_stores(self):
        started = asyncio.Event()
        pending = asyncio.Event()

        async def reopen(**_kwargs):
            self.baser.opened = True
            started.set()
            await pending.wait()

        self.baser.reopen = reopen
        task = asyncio.create_task(self.vaulting._build_vault_state(self.record))
        await started.wait()
        task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await task
        self.assertFalse(self.keeper.opened)
        self.assertFalse(self.baser.opened)
        self.assertFalse(self.cf.opened)

    async def test_creating_failure_clears_new_stores(self):
        self.setup_error = RuntimeError("setup interrupted")
        with self.assertRaises(RuntimeError):
            await self.vaulting._build_vault_state(self.record, creating=True)
        for store in (self.keeper, self.baser):
            self.assertFalse(store.opened)
            self.assertEqual(store.records, {})

    async def test_encrypted_open_rejects_missing_or_empty_aeid(self):
        for aeid in (None, ""):
            with self.subTest(aeid=aeid):
                self.setUp()
                if aeid is not None:
                    self.keeper.gbls["aeid"] = aeid
                with self.assertRaises(self.vaulting.RuntimeFault) as raised:
                    await self.vaulting._build_vault_state({**self.record, "encrypted": True}, bran="a" * 22)
                self.assertEqual(raised.exception.code, "AUTH_FAILED")
                self.assertFalse(self.keeper.opened)
                self.assertEqual(self.keeper.records, {"saved": "vault data"})


class RegistryAndLockBoundaryTest(unittest.IsolatedAsyncioTestCase):
    async def test_v2_registry_writes_atomically_per_key_closes_handles_and_rejects_blank_passcodes(self):
        vaulting = _load_module()
        v2_backing = {}
        closed_handles = []
        opened_gate = asyncio.Event()
        release_gate = asyncio.Event()

        class FakeV2Storage:
            def __init__(self):
                self._snapshot = dict(v2_backing)
                self._pending = {}

            def get(self, key, default=None):
                return self._snapshot.get(key, default)

            def __setitem__(self, key, value):
                self._snapshot[key] = value
                self._pending[key] = value

            def values(self):
                return list(self._snapshot.values())

            async def sync(self):
                # Mirrors IDBMap.set: writes only this tab's key into IndexedDB.
                v2_backing.update(self._pending)
                self._pending.clear()

            async def close(self):
                closed_handles.append("v2")

        async def open_storage(namespace):
            self.assertEqual(namespace, "fortweb-vault-registry-v2")
            return FakeV2Storage()

        async def open_legacy_webdb(*, name, stores, storageOpener=None, versioned=True):
            self.assertEqual((name, stores, versioned), ("fortweb-vault-registry", ["vaults."], False))

            async def close_legacy():
                closed_handles.append("legacy")

            store = SimpleNamespace(items={}, handle=SimpleNamespace(close=close_legacy))
            return SimpleNamespace(env=SimpleNamespace(open_db=lambda _name: store), close=lambda clear=False: None)

        async def noop():
            pass

        vaulting.configure_runtime(
            ensure_runtime_packages=noop,
            load_modules=lambda: {"webdbing": SimpleNamespace(WebDBer=SimpleNamespace(open=open_legacy_webdb))},
            clienter_factory=lambda: None,
            storage_opener=open_storage,
            wallet_storage_prefix="fortweb-vault-",
            registry_name="fortweb-vault-registry-v2",
            legacy_registry_name="fortweb-vault-registry",
            legacy_registry_store="vaults.",
            default_settings={},
            kf_state_subdb="kfst.",
        )

        builds = 0

        async def fake_build(record, *, bran="", creating=False):
            nonlocal builds
            builds += 1
            if builds == 1:
                opened_gate.set()
                await release_gate.wait()
            else:
                release_gate.set()
            return {"hby": SimpleNamespace(ks=None, db=None, cf=None)}

        vaulting._build_vault_state = fake_build
        orig_pysodium = sys.modules.get("pysodium")
        sys.modules["pysodium"] = types.SimpleNamespace(
            crypto_pwhash_ALG_ARGON2ID13=2,
            crypto_pwhash=lambda *, outlen, **_kw: b"x" * outlen,
        )
        try:
            for passcode in ("   ", "---"):
                with self.subTest(passcode=passcode):
                    with self.assertRaises(vaulting.RuntimeFault) as raised:
                        await vaulting.dispatch("vaults.create", {"name": "Vault", "passcode": passcode})
                    self.assertEqual(raised.exception.code, "VALIDATION")

            first = asyncio.create_task(vaulting.dispatch("vaults.create", {"name": "Shared", "passcode": "pass-1"}))
            await opened_gate.wait()
            second = asyncio.create_task(vaulting.dispatch("vaults.create", {"name": "Shared", "passcode": "pass-2"}))
            first_vault, second_vault = await asyncio.gather(first, second)
        finally:
            if orig_pysodium is None:
                sys.modules.pop("pysodium", None)
            else:
                sys.modules["pysodium"] = orig_pysodium

        ids = {first_vault["vault"]["id"], second_vault["vault"]["id"]}
        self.assertEqual(len(ids), 2)
        self.assertEqual(set(v2_backing), ids)
        listed_ids = {item["id"] for item in (await vaulting.dispatch("vaults.list", {}))["vaults"]}
        self.assertEqual(listed_ids, ids)
        self.assertEqual(closed_handles.count("v2"), 5)
        self.assertEqual(closed_handles.count("legacy"), 5)

    async def test_worker_locks_create_when_available_and_falls_back_without_web_locks(self):
        vaulting_mod = _load_module()
        proxies = []

        class Proxy:
            def __init__(self, fn):
                self.fn = fn
                self.destroyed = False

            def __call__(self, *args):
                return self.fn(*args)

            def destroy(self):
                self.destroyed = True

        def make_proxy(fn):
            proxy = Proxy(fn)
            proxies.append(proxy)
            return proxy

        js_mod = types.SimpleNamespace(
            navigator=SimpleNamespace(),
            location=SimpleNamespace(origin="app://local"),
            self=SimpleNamespace(postMessage=lambda _msg: None),
        )
        ffi = types.SimpleNamespace(create_proxy=make_proxy)
        stubs = {
            "fortweb_wallet_worker_test": None,
            "js": js_mod,
            "pyodide": types.SimpleNamespace(ffi=ffi),
            "pyodide.ffi": ffi,
            "polyscript": types.SimpleNamespace(config=SimpleNamespace(to_py=lambda: {})),
            "onboarding": types.SimpleNamespace(configure_runtime=lambda **_kw: None),
            "runtime_packages": types.SimpleNamespace(),
            "transporting": types.SimpleNamespace(BrowserClienter=object, configure_runtime=lambda **_kw: None),
            "vaulting": vaulting_mod,
        }
        originals = {name: sys.modules.get(name) for name in stubs}
        sys.modules.update({k: v for k, v in stubs.items() if v is not None})
        try:
            spec = importlib.util.spec_from_file_location("fortweb_wallet_worker_test", WORKER_PATH)
            worker = importlib.util.module_from_spec(spec)
            assert spec.loader is not None
            spec.loader.exec_module(worker)
        finally:
            for name, original in originals.items():
                if original is None:
                    sys.modules.pop(name, None)
                else:
                    sys.modules[name] = original

        async def fake_dispatch(method, params):
            if params.get("fail"):
                raise vaulting_mod.RuntimeFault("CONFLICT", "exists")
            return {"method": method}

        vaulting_mod.dispatch = fake_dispatch

        locked_names = []

        class FakeLocks:
            async def request(self, name, callback):
                locked_names.append(name)
                return await callback(None)

        js_mod.navigator = SimpleNamespace(locks=FakeLocks())
        self.assertEqual(await worker._dispatch("vaults.create", {}), {"method": "vaults.create"})
        self.assertEqual(await worker._dispatch("vaults.list", {}), {"method": "vaults.list"})
        with self.assertRaises(vaulting_mod.RuntimeFault) as raised:
            await worker._dispatch("vaults.create", {"fail": True})
        self.assertEqual(raised.exception.code, "CONFLICT")
        self.assertEqual(locked_names, [worker.REGISTRY_NAME, worker.REGISTRY_NAME])

        class SecurityError(Exception):
            name = "SecurityError"

        class InsecureLocks:
            async def request(self, _name, _callback):
                raise SecurityError("The operation is insecure.")

        for navigator in (SimpleNamespace(), SimpleNamespace(locks=InsecureLocks())):
            js_mod.navigator = navigator
            self.assertEqual(await worker._dispatch("vaults.create", {}), {"method": "vaults.create"})

        self.assertTrue(all(proxy.destroyed for proxy in proxies))


if __name__ == "__main__":
    unittest.main()
