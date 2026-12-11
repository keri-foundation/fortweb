import functools
import tempfile
import threading
import unittest
from http.client import HTTPConnection
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from scripts.serve_local import FortWebRequestHandler, FortWebServer, _contained_path


class ContainedPathTest(unittest.TestCase):
    def test_rejects_paths_outside_root(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir) / "fortweb"
            root.mkdir()

            self.assertEqual(
                _contained_path(root, "app/index.html"),
                root.resolve() / "app" / "index.html",
            )
            self.assertIsNone(_contained_path(root, "../outside.txt"))
            self.assertIsNone(_contained_path(root, "app/../../outside.txt"))

            outside = Path(temp_dir) / "outside"
            outside.mkdir()
            (root / "linked").symlink_to(outside, target_is_directory=True)
            self.assertIsNone(_contained_path(root, "linked/secret.txt"))

    def test_handler_rejects_encoded_alias_traversal(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir) / "fortweb"
            root.mkdir()
            handler = object.__new__(FortWebRequestHandler)
            handler.fortweb_root = root.resolve()
            invalid = str(root.resolve() / ".fortweb-invalid-path")

            self.assertEqual(
                handler.translate_path("/fortweb/%2e%2e/outside.txt"),
                invalid,
            )
            self.assertEqual(
                handler.translate_path("/fortweb/app/%2e%2e/%2e%2e/outside.txt"),
                invalid,
            )
            self.assertEqual(
                handler.translate_path("/fortweb/linked/secret.txt"),
                str(root.resolve() / "linked" / "secret.txt"),
            )

    def test_handler_serves_packaged_runtime_closure_and_wheels(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir) / "fortweb"
            runtime = root / "dist" / "runtime"
            closure = runtime / "runtime-closure.json"
            wheel = runtime / "wheels" / "example.whl"
            wheel.parent.mkdir(parents=True)
            closure.write_text("{}")
            wheel.write_bytes(b"wheel")

            handler = object.__new__(FortWebRequestHandler)
            handler.fortweb_root = root.resolve()

            self.assertEqual(
                handler.translate_path("/fortweb/runtime-closure.json"),
                str(closure.resolve()),
            )
            self.assertEqual(
                handler.translate_path("/fortweb/wheels/example.whl"),
                str(wheel.resolve()),
            )
            self.assertEqual(
                handler.translate_path("/fortweb/wheels/%2e%2e/outside.whl"),
                str(root.resolve() / ".fortweb-invalid-path"),
            )

            # Explicit artifact serving must not read the source or a sibling tree.
            handler.runtime_dir = runtime.resolve()
            (root / "app").mkdir()
            (root / "app" / "source-only.js").write_text("source")
            (runtime / "app").mkdir()
            (runtime / "app" / "index.html").write_text("artifact")
            (runtime / "app" / "linked.js").symlink_to(root / "app" / "source-only.js")
            self.assertEqual(handler.translate_path("/fortweb/app/"), str((runtime / "app" / "index.html").resolve()))
            self.assertEqual(handler.translate_path("/fortweb/runtime-closure.json"), str(closure.resolve()))
            self.assertEqual(handler.translate_path("/fortweb/wheels/example.whl"), str(wheel.resolve()))
            for route in ("/fortweb/app/source-only.js", "/fortweb/app/linked.js", "/fortweb/scripts/serve_local.py",
                          "/fortweb/app/../runtime-closure.json", "/fortweb/wheels/", "/outside.txt"):
                with self.subTest(route=route):
                    self.assertEqual(handler.translate_path(route), str(root.resolve() / ".fortweb-invalid-path"))


class ProxyTargetTest(unittest.TestCase):
    def _target(self, path):
        handler = object.__new__(FortWebRequestHandler)
        handler.path = path
        return handler._proxy_target_url()

    def test_accepts_explicit_loopback_target(self):
        self.assertEqual(
            self._target("/_fortweb_proxy/http/127.0.0.1:9723/bootstrap/config?region=local"),
            "http://127.0.0.1:9723/bootstrap/config?region=local",
        )

    def test_rejects_non_loopback_or_implicit_port(self):
        with self.assertRaises(ValueError):
            self._target("/_fortweb_proxy/http/example.com:9723/bootstrap/config")
        with self.assertRaises(ValueError):
            self._target("/_fortweb_proxy/http/127.0.0.1/bootstrap/config")


class ProxyResponseTest(unittest.TestCase):
    def _serve(self, server):
        self.addCleanup(server.server_close)
        thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.02})
        thread.start()
        self.addCleanup(thread.join)
        self.addCleanup(server.shutdown)
        return server.server_address[1]

    def test_streams_event_before_upstream_eof(self):
        first = b"id: 1\ndata: first\n\n"
        second = b"id: 2\ndata: second\n\n"
        release = threading.Event()
        first_written = threading.Event()

        class Upstream(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def do_GET(self):
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream; charset=utf-8")
                self.send_header("Transfer-Encoding", "chunked")
                self.end_headers()
                self._chunk(first)
                first_written.set()
                if release.wait(5):
                    self._chunk(second)
                self.wfile.write(b"0\r\n\r\n")
                self.wfile.flush()

            def _chunk(self, data):
                self.wfile.write(f"{len(data):x}\r\n".encode() + data + b"\r\n")
                self.wfile.flush()

        upstream = self._serve(ThreadingHTTPServer(("127.0.0.1", 0), Upstream))
        handler = functools.partial(FortWebRequestHandler, fortweb_root=Path.cwd())
        proxy = self._serve(FortWebServer(("127.0.0.1", 0), handler))
        connection = HTTPConnection("127.0.0.1", proxy, timeout=2)
        try:
            connection.request("GET", f"/_fortweb_proxy/http/127.0.0.1:{upstream}/mailbox")
            self.assertTrue(first_written.wait(2))
            response = connection.getresponse()
            self.assertEqual(response.status, 200)
            self.assertEqual(response.getheader("Content-Type"), "text/event-stream; charset=utf-8")
            self.assertEqual(response.getheader("Cross-Origin-Embedder-Policy"), "require-corp")
            self.assertIsNone(response.getheader("Transfer-Encoding"))
            self.assertIsNone(response.getheader("Content-Length"))
            self.assertEqual(response.read(len(first)), first)
            release.set()
            self.assertEqual(response.read(), second)
        finally:
            release.set()
            connection.close()


if __name__ == "__main__":
    unittest.main()
