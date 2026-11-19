"""Test wallet-service HTTPS and explicit local development routing."""

import importlib.util
import sys
import types
import unittest
from pathlib import Path


MODULE_PATH = Path(__file__).resolve().parent.parent / "app/runtime/transporting.py"


class RuntimeFault(Exception):
    def __init__(self, code, message):
        super().__init__(message)
        self.code = code


def _load_module():
    name = "fortweb_transporting_test"
    original = {key: sys.modules.get(key) for key in (name, "js", "vaulting")}
    sys.modules["js"] = types.SimpleNamespace()
    sys.modules["vaulting"] = types.SimpleNamespace(RuntimeFault=RuntimeFault)
    spec = importlib.util.spec_from_file_location(name, MODULE_PATH)
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    try:
        spec.loader.exec_module(module)
        return module
    finally:
        for key, value in original.items():
            if value is None:
                sys.modules.pop(key, None)
            else:
                sys.modules[key] = value


class SurfaceKelReplayTest(unittest.TestCase):
    def test_replay_preserves_witness_attachments_and_rebuilds_only_missing_events(self):
        transporting = _load_module()
        inception = b"0:inception"
        witnessed_rotation = b"2:rotation-with-witness-receipts"
        transporting.vaulting.load_modules = lambda: {
            "serdering": types.SimpleNamespace(
                SerderKERI=lambda *, raw: types.SimpleNamespace(
                    sn=int(raw[:1]), ked={}
                )
            )
        }
        fallback_calls = []

        def own_event(*, sn):
            fallback_calls.append(sn)
            return b"1:missing-event"

        hab = types.SimpleNamespace(
            pre="controller",
            db=types.SimpleNamespace(
                clonePreIter=lambda *, pre: iter([inception, witnessed_rotation])
            ),
            msgOwnEvent=own_event,
        )
        self.assertEqual(
            list(transporting._iter_surface_keystate_messages(hab=hab, start_sn=1, end_sn=2)),
            [(1, b"1:missing-event"), (2, witnessed_rotation)],
        )
        self.assertEqual(fallback_calls, [1])


class ProxyUrlTest(unittest.TestCase):
    def test_only_explicit_loopback_services_use_development_proxy(self):
        transporting = _load_module()
        transporting._CONFIG.update(
            origin=lambda: "http://127.0.0.1:8040",
            kf_proxy_prefix="/_fortweb_proxy",
            allow_local_http=True,
        )
        for url in ("https://keri.example/oobi/aid", "http://127.0.0.1:8040/local",
                    "/relative", "", "http://localhost/oobi", "wss://localhost:9723/"):
            with self.subTest(url=url):
                self.assertEqual(transporting.proxy_url(url), url)
        for host in ("127.0.0.1", "localhost", "[::1]"):
            with self.subTest(host=host):
                self.assertEqual(
                    transporting.proxy_url(f"http://{host}:9723/bootstrap/config?region=local"),
                    f"http://127.0.0.1:8040/_fortweb_proxy/http/{host}:9723/bootstrap/config?region=local",
                )


class SurfaceKeystateSyncTest(unittest.IsolatedAsyncioTestCase):
    async def test_cached_inception_is_sent_only_once(self):
        transporting = _load_module()
        state = {}
        transporting.vaulting.require_open_state = lambda: state
        transporting._CONFIG["cesr_timeout_ms"] = 1_000
        transporting._iter_surface_keystate_messages = lambda **_: [(0, b"inception")]
        sent = []

        async def send(_, msg, **kwargs):
            sent.append(msg)

        transporting.send_kf_event = send
        hab = types.SimpleNamespace(pre="controller", kever=types.SimpleNamespace(sn=0))
        for _ in range(2):
            await transporting._ensure_surface_keystate(
                hab, surface_name="account", surface_url="https://example.invalid"
            )

        self.assertEqual(sent, [b"inception"])


class WalletServiceTrafficTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.transporting = _load_module()
        self.transporting.configure_runtime(
            origin=lambda: "http://127.0.0.1:8040",
            default_boot_url="https://boot.example",
            kf_proxy_prefix="/_fortweb_proxy",
            bootstrap_timeout_ms=1_000,
            cesr_timeout_ms=1_000,
            reply_message_limit=16,
            reply_step_limit=4_096,
        )
        self.calls = []
        self.response = types.SimpleNamespace(status=200)

        async def fetch(url, options):
            self.calls.append((url, options))
            return self.response

        self.transporting.js = types.SimpleNamespace(
            Headers=types.SimpleNamespace(new=dict),
            Object=types.SimpleNamespace(new=types.SimpleNamespace),
            fetch=fetch,
        )

    async def test_https_wallet_data_uses_fetch_without_redirects_or_proxy_downgrade(self):
        for url in ("https://boot.example/bootstrap/config", "https://witness.example/",
                    "https://watcher.example/query", "https://new-contact.example/oobi/aid",
                    "https://localhost:9723/oobi"):
            with self.subTest(url=url):
                result = await self.transporting.fetch_response(url)
                self.assertIs(result, self.response)
                target, options = self.calls[-1]
                self.assertEqual(target, url)
                self.assertEqual(options.redirect, "error")

    async def test_production_rejects_cleartext_and_invalid_urls_before_fetch(self):
        for url in ("http://service.example/oobi", "http://localhost:9723/oobi",
                    "http://127.0.0.1:9723/oobi", "/oobi", "", "data:text/plain,data",
                    "javascript:alert(1)", "wss://service.example/", "https://",
                    "https://service.example:bad/", "https://service.example:65536/",
                    "https://user:password@service.example/", "https://service.example/\npath"):
            with self.subTest(url=url):
                with self.assertRaises(RuntimeFault) as raised:
                    await self.transporting.fetch_response(url)
                self.assertEqual(raised.exception.code, "VALIDATION")
        self.assertEqual(self.calls, [])

    async def test_development_allows_only_loopback_http(self):
        self.transporting._CONFIG["allow_local_http"] = True
        for host in ("127.0.0.1", "localhost", "[::1]"):
            with self.subTest(host=host):
                await self.transporting.fetch_response(f"http://{host}:9723/oobi")
                self.assertEqual(
                    self.calls[-1][0],
                    f"http://127.0.0.1:8040/_fortweb_proxy/http/{host}:9723/oobi",
                )
        self.calls.clear()
        for url in ("http://service.example/oobi", "http://192.168.1.10/oobi",
                    "http://localhost.example/oobi", "http://evil.example\\@localhost:9723/oobi",
                    "http://user@localhost:9723/oobi", "http://local\nhost:9723/oobi"):
            with self.subTest(url=url):
                with self.assertRaises(RuntimeFault):
                    await self.transporting.fetch_response(url)
        self.assertEqual(self.calls, [])

    async def test_fetch_redirect_failure_is_a_network_error(self):
        async def redirect(url, options):
            self.assertEqual(options.redirect, "error")
            raise TypeError("Fetch refused redirect")

        self.transporting.js.fetch = redirect
        with self.assertRaises(RuntimeFault) as raised:
            await self.transporting.fetch_response("https://service.example/redirect")
        self.assertEqual(raised.exception.code, "NETWORK_ERROR")

    async def test_post_cesr_omits_forbidden_content_length_header(self):
        class FakeHeaders(dict):
            def set(self, key, value):
                self[key] = value

        self.transporting.js.Headers = types.SimpleNamespace(new=FakeHeaders)
        self.transporting.js.Uint8Array = types.SimpleNamespace(new=lambda buf: buf)
        self.response = types.SimpleNamespace(
            status=200,
            headers={},
            arrayBuffer=self._empty_buffer,
        )
        await self.transporting.post_cesr("https://service.example/", body=b"{}", destination="BDest")
        await self.transporting.post_cesr_stream("https://service.example/", ims=b"{}", destination="BDest")
        self.assertEqual(len(self.calls), 2)
        for _url, options in self.calls:
            self.assertNotIn("Content-Length", options.headers)
            self.assertEqual(options.headers["Content-Type"], "application/cesr")
            self.assertEqual(options.headers["CESR-DESTINATION"], "BDest")

    async def _empty_buffer(self):
        return types.SimpleNamespace(to_py=lambda: memoryview(b""))


class BoundKfReplyTest(unittest.TestCase):
    def test_requires_parser_accepted_reply_for_this_request_recipient(self):
        transporting = _load_module()
        last = types.SimpleNamespace(
            said="EReply", pre="BBoot", raw=b"reply",
            ked={"t": "exn", "r": "/operations/status", "ri": "EAccount",
                 "a": {"request_said": "ERequest"}},
        )
        transporting._split_cesr_stream = lambda _: [last]
        transporting._kf_reply_parser_version = lambda _: object()
        transporting._new_kf_reply_parser_context = lambda *_args, **_kwargs: (
            None, types.SimpleNamespace(processEscrows=lambda: None), None, None,
        )
        transporting._consume_cesr_reply = lambda *_args, **_kwargs: None
        transporting._restore_sender_kever_from_state = lambda *_args: None
        accepted = {("EReply",): last}
        hby = types.SimpleNamespace(
            kevers={"BBoot": object()}, db=types.SimpleNamespace(
                exns=types.SimpleNamespace(get=lambda keys: accepted.get(keys)),
            ),
        )

        def read():
            return transporting.parse_cesr_reply(
                hby, b"reply", "", expected_route="/operations/status", expected_sender="BBoot",
                expected_request_said="ERequest", expected_receiver="EAccount",
            )

        self.assertEqual(read()["payload"], {"request_said": "ERequest"})
        for name in ("unverified", "different request", "different recipient"):
            with self.subTest(name=name):
                accepted[("EReply",)] = last
                last.ked["a"]["request_said"] = "ERequest"
                last.ked["ri"] = "EAccount"
                if name == "unverified":
                    accepted.clear()
                elif name == "different request":
                    last.ked["a"]["request_said"] = "EOther"
                else:
                    last.ked["ri"] = "EOther"
                with self.assertRaisesRegex(RuntimeFault, "verified reply bound"):
                    read()


if __name__ == "__main__":
    unittest.main()
