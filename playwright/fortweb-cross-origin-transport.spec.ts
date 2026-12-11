import { expect, test } from "@playwright/test";
import { execFileSync } from "node:child_process";
import { mkdtempSync, readFileSync, rmSync, statSync } from "node:fs";
import http from "node:http";
import https from "node:https";
import type { AddressInfo } from "node:net";
import os from "node:os";
import path from "node:path";

const RUNTIME_DIR = path.resolve(process.env["FORTWEB_RUNTIME_DIR"] ?? "dist/runtime");
const EXPECTED_ATTACHMENT = "-AABAAtestAttachmentSignature000000000000000000000000000000000000000000000000000000000000";
const OPERATOR_AID = "EGqt2oX6SPANU7CXCNo6XTaR-RDkmw07emyZ-Fkjc0tW";

// Valid KERI v2 icp event with attached CESR signature (matches scripts/serve_local.py OOBI_BODY).
const SAMPLE_CESR_QUERY_B64 =
    "eyJ2IjoiS0VSSUNBQUNBQUpTT05BQUV0LiIsInQiOiJpY3AiLCJkIjoiRUdxdDJvWDZTUEFOVTdD" +
    "WENObzZYVGFSLVJEa213MDdlbXlaLUZramMwdFciLCJpIjoiRUdxdDJvWDZTUEFOVTdDWENObzZY" +
    "VGFSLVJEa213MDdlbXlaLUZramMwdFciLCJzIjoiMCIsImt0IjoiMSIsImsiOlsiREMtUUpDU3BS" +
    "TmF3alg3UXNnSGE2RWQ3U2FOajVaMEdJbHpEZkRSY0NQR1ciXSwibnQiOiIxIiwibiI6WyJFS2Qz" +
    "M29jTU1CTWxqcWd4RF95cTI0OHk0Sk9JTy1uRDM3YTVyT1BpeVhhVCJdLCJidCI6IjAiLCJiIjpb" +
    "XSwiYyI6W10sImEiOltdfS1DQVgtS0FXQUFDWmktLVhxRDFHOUo5bG5SRm9lSk9BUmR2dWtpMDJB" +
    "aVFOMkNJdldsWFgtelE1Mko2V25oOWhpNndFTjNSWmE0aGlMby03elpMcjVmRVY5MENVRWM0Rw==";

const MIME_TYPES: Record<string, string> = {
    ".css": "text/css; charset=utf-8",
    ".html": "text/html; charset=utf-8",
    ".js": "application/javascript; charset=utf-8",
    ".json": "application/json; charset=utf-8",
    ".mjs": "application/javascript; charset=utf-8",
    ".py": "text/x-python; charset=utf-8",
    ".toml": "application/toml; charset=utf-8",
    ".wasm": "application/wasm",
    ".whl": "application/octet-stream",
    ".zip": "application/zip",
};

const HARNESS_HTML = `<!doctype html>
<html lang="en">
<head>
    <meta charset="utf-8">
    <title>FortWeb Cross-Origin Transport Test</title>
</head>
<body>
    <pre id="status">booting</pre>
    <script type="module">
        import { PyWorker } from "/fortweb/vendor/pyscript/2025.11.2/core.js";
        import { parse as parseToml } from "/fortweb/vendor/pyscript/2025.11.2/toml-BK2RWy-G.js";

        const configUrl = "/fortweb/pyscript-ci.toml";
        const workerUrl = "/_transport-test/worker.py";
        let activeWorker = null;

        async function waitForReady(worker) {
            const deadline = performance.now() + 15_000;
            let lastError = null;
            while (performance.now() < deadline) {
                try {
                    const raw = await worker.sync.run_op(JSON.stringify({ op: "probe" }));
                    const parsed = JSON.parse(raw);
                    if (parsed.ok === true && parsed.ready === true) {
                        return;
                    }
                } catch (error) {
                    lastError = error;
                }
                await new Promise((resolve) => window.setTimeout(resolve, 25));
            }
            throw new Error(\`Transport test worker did not become ready: \${String(lastError)}\`);
        }

        window.transportHarness = {
            async boot() {
                const response = await fetch(configUrl);
                if (!response.ok) {
                    throw new Error(\`Unable to fetch \${configUrl}: HTTP \${response.status}\`);
                }
                const config = parseToml(await response.text());
                const absoluteConfigUrl = new URL(configUrl, window.location.href);
                config.interpreter = new URL(String(config.interpreter), absoluteConfigUrl).href;
                config.fort_runtime_packages.package_base = new URL(".", absoluteConfigUrl).href;
                config.fort_wallet_service_http_local_dev = false;
                activeWorker = await PyWorker(workerUrl, {
                    type: "pyodide",
                    configURL: configUrl,
                    config,
                    version: config.interpreter,
                });
                await waitForReady(activeWorker);
                return {
                    windowCrossOriginIsolated: Boolean(window.crossOriginIsolated),
                    windowOrigin: window.location.origin,
                };
            },
            async run(payload) {
                const raw = await activeWorker.sync.run_op(JSON.stringify(payload));
                return JSON.parse(raw);
            },
            terminate() {
                activeWorker?.terminate();
                activeWorker = null;
            },
        };
        document.querySelector("#status").textContent = "ready";
        window.transportHarnessReady = true;
    </script>
</body>
</html>
`;

const WORKER_PYTHON = `from __future__ import annotations

import base64
import importlib
import json
from contextlib import aclosing

import js

import mailbox_transport
import runtime_packages
import transporting
import vaulting


_CONFIGURED = False


def _load_modules():
    return {
        "serdering": importlib.import_module("keri.core.serdering"),
    }


def _configure():
    global _CONFIGURED
    if _CONFIGURED:
        return
    vaulting.configure_runtime(
        ensure_runtime_packages=runtime_packages.ensure_runtime_packages,
        load_modules=_load_modules,
        clienter_factory=transporting.BrowserClienter,
        storage_opener=None,
        wallet_storage_prefix="fortweb-transport-test",
        registry_name="fortweb-transport-test-registry",
        registry_store="registry",
        legacy_root_salt="",
        passcode_kdf_defaults={},
        default_settings={},
        kf_state_subdb="kf.",
    )
    transporting.configure_runtime(
        origin=lambda: str(getattr(js.self, "origin", "") or ""),
        default_boot_url="",
        kf_proxy_prefix="/_fortweb_proxy",
        bootstrap_timeout_ms=10_000,
        cesr_timeout_ms=10_000,
        reply_message_limit=32,
        reply_step_limit=2048,
        allow_local_http=False,
    )
    _CONFIGURED = True


async def run_op(raw_request):
    req = json.loads(str(raw_request))
    op = req.get("op")
    if op == "probe":
        return json.dumps({"ok": True, "ready": True})

    _configure()
    if op == "init":
        await runtime_packages.ensure_runtime_packages()
        return json.dumps({
            "ok": True,
            "workerCrossOriginIsolated": bool(getattr(js.self, "crossOriginIsolated", False)),
            "workerOrigin": str(getattr(js.self, "origin", "") or ""),
            "proxiedHttpsSample": transporting.proxy_url(req["sampleHttpsUrl"]),
        })

    if op == "put_stream":
        try:
            body = await mailbox_transport.put_stream(
                req["url"],
                req["operator"],
                req["raw"].encode("utf-8"),
            )
            return json.dumps({"ok": True, "body": body.decode("utf-8")})
        except vaulting.RuntimeFault as fault:
            return json.dumps({"ok": False, "code": fault.code, "message": str(fault)})

    if op == "post_cesr":
        try:
            raw_bytes, attachment_header = await transporting.post_cesr(
                req["url"],
                body=req["body"].encode("utf-8"),
                attachment=req.get("attachment", "").encode("utf-8") if req.get("attachment") else None,
                destination=req.get("destination", ""),
            )
            return json.dumps({
                "ok": True,
                "body": raw_bytes.decode("utf-8"),
                "attachment": attachment_header,
            })
        except vaulting.RuntimeFault as fault:
            return json.dumps({"ok": False, "code": fault.code, "message": str(fault)})

    if op == "poll_sse":
        query_bytes = base64.b64decode(req["queryB64"])
        notify_url = req["notifyUrl"]
        frames = []
        try:
            async with aclosing(
                mailbox_transport.poll_frames(req["url"], operator=req["operator"], query=query_bytes)
            ) as stream:
                async for ordinal, topic, raw in stream:
                    frame = {"ordinal": ordinal, "topic": topic, "data": raw.decode("utf-8")}
                    frames.append(frame)
                    if ordinal == 0:
                        opts = js.Object.new()
                        opts.method = "POST"
                        opts.body = json.dumps(frame)
                        ack = await js.fetch(notify_url, opts)
                        if not ack.ok:
                            raise RuntimeError(f"SSE ack endpoint failed: HTTP {ack.status}")
            return json.dumps({"ok": True, "frames": frames})
        except Exception as exc:
            code = exc.code if isinstance(exc, vaulting.RuntimeFault) else type(exc).__name__
            return json.dumps({"ok": False, "code": code, "message": str(exc), "frames": frames})

    raise ValueError(f"Unknown transport test op: {op}")


__export__ = ["run_op"]
`;

type RecordedRequest = {
    method: string;
    path: string;
    headers: http.IncomingHttpHeaders;
    body: string;
};

function createSelfSignedCert(): { dir: string; key: Buffer; cert: Buffer } {
    const dir = mkdtempSync(path.join(os.tmpdir(), "fortweb-cors-tls-"));
    const keyPath = path.join(dir, "key.pem");
    const certPath = path.join(dir, "cert.pem");
    execFileSync(
        "openssl",
        [
            "req",
            "-x509",
            "-newkey",
            "rsa:2048",
            "-keyout",
            keyPath,
            "-out",
            certPath,
            "-days",
            "1",
            "-nodes",
            "-subj",
            "/CN=127.0.0.1",
            "-addext",
            "subjectAltName=IP:127.0.0.1",
        ],
        { stdio: "pipe" },
    );
    return {
        dir,
        key: readFileSync(keyPath),
        cert: readFileSync(certPath),
    };
}

function readRequestBody(req: http.IncomingMessage): Promise<string> {
    return new Promise((resolve, reject) => {
        const chunks: Buffer[] = [];
        req.on("data", (chunk: Buffer) => chunks.push(chunk));
        req.on("end", () => resolve(Buffer.concat(chunks).toString("utf8")));
        req.on("error", reject);
    });
}

function resolveRuntimeAsset(requestPath: string): string | null {
    if (!requestPath.startsWith("/fortweb/")) {
        return null;
    }
    const relative = requestPath.slice("/fortweb/".length);
    if (!relative || relative.includes("..") || relative.includes("\\") || relative.includes("%")) {
        return null;
    }
    const resolved = path.resolve(RUNTIME_DIR, relative);
    if (!resolved.startsWith(`${RUNTIME_DIR}${path.sep}`)) {
        return null;
    }
    try {
        if (!statSync(resolved).isFile()) {
            return null;
        }
    } catch {
        return null;
    }
    return resolved;
}

test.describe("Direct cross-origin browser transport under COOP + COEP", () => {
    test("enforces CORS preflight, exposed headers, incremental SSE, and fail-closed blocking without proxy", async ({
        browser,
    }) => {
        test.setTimeout(180_000);

        const tls = createSelfSignedCert();
        const proxyRequests: string[] = [];
        const remoteRequests: RecordedRequest[] = [];
        let sseStreamEnded = false;
        let frame0DeliveredBeforeEof = false;
        let releaseSecondFrame!: () => void;
        const secondFrameGate = new Promise<void>((resolve) => {
            releaseSecondFrame = resolve;
        });

        // Origin A: serves built FortWeb runtime + harness under COOP/COEP with NO /_fortweb_proxy.
        const appServer = http.createServer(async (req, res) => {
            const urlPath = new URL(req.url ?? "/", "http://127.0.0.1").pathname;
            res.setHeader("Cross-Origin-Opener-Policy", "same-origin");
            res.setHeader("Cross-Origin-Embedder-Policy", "require-corp");
            res.setHeader("Cross-Origin-Resource-Policy", "same-origin");
            res.setHeader("Cache-Control", "no-store");

            if (urlPath.startsWith("/_fortweb_proxy")) {
                proxyRequests.push(urlPath);
                res.writeHead(404, { "Content-Type": "text/plain" });
                res.end("Proxy disabled");
                return;
            }
            if (urlPath === "/_transport-test/harness.html") {
                res.writeHead(200, { "Content-Type": "text/html; charset=utf-8" });
                res.end(HARNESS_HTML);
                return;
            }
            if (urlPath === "/_transport-test/worker.py") {
                res.writeHead(200, { "Content-Type": "text/x-python; charset=utf-8" });
                res.end(WORKER_PYTHON);
                return;
            }
            if (urlPath === "/_transport-test/sse-ack" && req.method === "POST") {
                await readRequestBody(req);
                frame0DeliveredBeforeEof = !sseStreamEnded;
                releaseSecondFrame();
                res.writeHead(200, { "Content-Type": "application/json" });
                res.end(JSON.stringify({ acknowledged: true, beforeEof: frame0DeliveredBeforeEof }));
                return;
            }

            const assetPath = resolveRuntimeAsset(urlPath);
            if (!assetPath) {
                res.writeHead(404, { "Content-Type": "text/plain" });
                res.end("Not found");
                return;
            }
            const ext = path.extname(assetPath).toLowerCase();
            res.writeHead(200, { "Content-Type": MIME_TYPES[ext] ?? "application/octet-stream" });
            res.end(readFileSync(assetPath));
        });

        await new Promise<void>((resolve) => appServer.listen(0, "127.0.0.1", resolve));
        const appPort = (appServer.address() as AddressInfo).port;
        const appOrigin = `http://127.0.0.1:${appPort}`;

        // Origin B: separate HTTPS origin exercising real CORS preflight, exposed headers, CORP, and SSE.
        const remoteServer = https.createServer({ key: tls.key, cert: tls.cert }, async (req, res) => {
            const urlPath = new URL(req.url ?? "/", "https://127.0.0.1").pathname;
            const body = await readRequestBody(req);
            remoteRequests.push({
                method: req.method ?? "GET",
                path: urlPath,
                headers: { ...req.headers },
                body,
            });

            if (urlPath === "/no-cors") {
                // Deliberately omit CORS and CORP headers.
                res.writeHead(200, { "Content-Type": "application/cesr" });
                res.end('{"blocked":true}');
                return;
            }

            const setCors = (methods: string, allowHeaders: string, exposeHeaders?: string) => {
                res.setHeader("Access-Control-Allow-Origin", appOrigin);
                res.setHeader("Access-Control-Allow-Methods", methods);
                res.setHeader("Access-Control-Allow-Headers", allowHeaders);
                res.setHeader("Cross-Origin-Resource-Policy", "cross-origin");
                if (exposeHeaders) {
                    res.setHeader("Access-Control-Expose-Headers", exposeHeaders);
                }
            };

            if (urlPath === "/cesr-put") {
                setCors("PUT, OPTIONS", "Content-Type, CESR-DESTINATION");
                if (req.method === "OPTIONS") {
                    res.writeHead(204);
                    res.end();
                    return;
                }
                res.writeHead(200, { "Content-Type": "text/plain; charset=utf-8" });
                res.end(`put-ok:${body.length}:${req.headers["cesr-destination"] ?? ""}`);
                return;
            }

            if (urlPath === "/cesr-post-exposed" || urlPath === "/cesr-post-hidden") {
                setCors(
                    "POST, OPTIONS",
                    "Content-Type, CESR-ATTACHMENT, CESR-DESTINATION",
                    urlPath === "/cesr-post-exposed" ? "CESR-ATTACHMENT" : undefined,
                );
                if (req.method === "OPTIONS") {
                    res.writeHead(204);
                    res.end();
                    return;
                }
                res.writeHead(200, {
                    "Content-Type": "application/cesr",
                    "CESR-ATTACHMENT": EXPECTED_ATTACHMENT,
                });
                res.end(JSON.stringify({ route: urlPath }));
                return;
            }

            if (urlPath === "/mailbox-sse") {
                setCors("POST, OPTIONS", "Content-Type, Accept, CESR-ATTACHMENT, CESR-DESTINATION");
                if (req.method === "OPTIONS") {
                    res.writeHead(204);
                    res.end();
                    return;
                }
                res.writeHead(200, {
                    "Content-Type": "text/event-stream",
                    "Cache-Control": "no-cache",
                });
                res.flushHeaders();
                res.write('id: 0\nevent: /credential\ndata: {"frame":0}\n\n');
                await Promise.race([
                    secondFrameGate,
                    new Promise<void>((resolve) => setTimeout(resolve, 15_000)),
                ]);
                res.write('id: 1\nevent: /receipt\ndata: {"frame":1}\n\n');
                sseStreamEnded = true;
                res.end();
                return;
            }

            res.writeHead(404);
            res.end();
        });

        await new Promise<void>((resolve) => remoteServer.listen(0, "127.0.0.1", resolve));
        const remotePort = (remoteServer.address() as AddressInfo).port;
        const remoteOrigin = `https://127.0.0.1:${remotePort}`;

        // Only this test context trusts the disposable loopback self-signed TLS cert.
        const context = await browser.newContext({ ignoreHTTPSErrors: true });
        const page = await context.newPage();

        try {
            await page.goto(`${appOrigin}/_transport-test/harness.html`);
            await page.waitForFunction(() => (window as { transportHarnessReady?: boolean }).transportHarnessReady === true);

            const bootInfo = await page.evaluate(() =>
                (window as unknown as { transportHarness: { boot(): Promise<{ windowCrossOriginIsolated: boolean; windowOrigin: string }> } })
                    .transportHarness.boot(),
            );
            expect(bootInfo.windowCrossOriginIsolated).toBe(true);
            expect(bootInfo.windowOrigin).toBe(appOrigin);

            const runWorker = async (payload: Record<string, unknown>) =>
                page.evaluate(
                    (request) =>
                        (window as unknown as { transportHarness: { run(p: Record<string, unknown>): Promise<Record<string, unknown>> } })
                            .transportHarness.run(request),
                    payload,
                );

            const initResult = await runWorker({
                op: "init",
                sampleHttpsUrl: `${remoteOrigin}/cesr-put`,
            });
            expect(initResult).toEqual({
                ok: true,
                workerCrossOriginIsolated: true,
                workerOrigin: appOrigin,
                // With allow_local_http=False, proxy_url must be a complete no-op.
                proxiedHttpsSample: `${remoteOrigin}/cesr-put`,
            });

            // 0. Cleartext http:// remains rejected when allow_local_http=False.
            const cleartextResult = await runWorker({
                op: "post_cesr",
                url: `${appOrigin}/cleartext-forbidden`,
                body: '{"t":"exn"}',
            });
            expect(cleartextResult["ok"]).toBe(false);
            expect(cleartextResult["code"]).toBe("VALIDATION");

            // 1. OPTIONS preflight + PUT with Content-Type: application/cesr and CESR-DESTINATION.
            const putPayload = '{"v":"KERICAACAAJSONAAEt.","t":"icp"}';
            const putResult = await runWorker({
                op: "put_stream",
                url: `${remoteOrigin}/cesr-put`,
                operator: OPERATOR_AID,
                raw: putPayload,
            });
            expect(putResult).toEqual({
                ok: true,
                body: `put-ok:${putPayload.length}:${OPERATOR_AID}`,
            });

            const putSequence = remoteRequests.filter((row) => row.path === "/cesr-put");
            expect(putSequence.map((row) => row.method)).toEqual(["OPTIONS", "PUT"]);
            const putPreflightHeaders = String(putSequence[0].headers["access-control-request-headers"] ?? "").toLowerCase();
            expect(putPreflightHeaders).toContain("cesr-destination");
            expect(putPreflightHeaders).toContain("content-type");
            expect(putPreflightHeaders).not.toContain("content-length");
            expect(putSequence[1].headers["origin"]).toBe(appOrigin);
            expect(putSequence[1].headers["content-type"]).toBe("application/cesr");
            expect(putSequence[1].headers["cesr-destination"]).toBe(OPERATOR_AID);

            // 2a. POST CESR reading CESR-ATTACHMENT succeeds when Access-Control-Expose-Headers exposes it.
            const exposedPost = await runWorker({
                op: "post_cesr",
                url: `${remoteOrigin}/cesr-post-exposed`,
                body: '{"t":"exn","r":"/exposed"}',
                attachment: "-AABAAreq",
                destination: OPERATOR_AID,
            });
            expect(exposedPost).toEqual({
                ok: true,
                body: JSON.stringify({ route: "/cesr-post-exposed" }),
                attachment: EXPECTED_ATTACHMENT,
            });

            // 2b. Negative check: omitting Access-Control-Expose-Headers hides CESR-ATTACHMENT from the worker.
            const hiddenPost = await runWorker({
                op: "post_cesr",
                url: `${remoteOrigin}/cesr-post-hidden`,
                body: '{"t":"exn","r":"/hidden"}',
                attachment: "-AABAAreq",
                destination: OPERATOR_AID,
            });
            expect(hiddenPost).toEqual({
                ok: true,
                body: JSON.stringify({ route: "/cesr-post-hidden" }),
                attachment: "",
            });

            // 3. POST SSE streaming delivers framed events incrementally before EOF under COEP: require-corp.
            const sseResult = await runWorker({
                op: "poll_sse",
                url: `${remoteOrigin}/mailbox-sse`,
                operator: OPERATOR_AID,
                queryB64: SAMPLE_CESR_QUERY_B64,
                notifyUrl: `${appOrigin}/_transport-test/sse-ack`,
            });
            expect(sseResult).toEqual({
                ok: true,
                frames: [
                    { ordinal: 0, topic: "/credential", data: '{"frame":0}' },
                    { ordinal: 1, topic: "/receipt", data: '{"frame":1}' },
                ],
            });
            expect(frame0DeliveredBeforeEof).toBe(true);
            const sseSequence = remoteRequests.filter((row) => row.path === "/mailbox-sse");
            expect(sseSequence.map((row) => row.method)).toEqual(["OPTIONS", "POST"]);
            expect(sseSequence[1].headers["accept"]).toBe("text/event-stream");
            expect(sseSequence[1].headers["content-type"]).toBe("application/cesr");
            expect(sseSequence[1].headers["cesr-destination"]).toBe(OPERATOR_AID);
            expect(String(sseSequence[1].headers["cesr-attachment"] ?? "")).toMatch(/^-CAX-/);

            // 4. Negative check: missing CORS / CORP headers blocks cross-origin request cleanly as NETWORK_ERROR.
            const blockedResult = await runWorker({
                op: "post_cesr",
                url: `${remoteOrigin}/no-cors`,
                body: '{"t":"exn","r":"/no-cors"}',
                destination: OPERATOR_AID,
            });
            expect(blockedResult["ok"]).toBe(false);
            expect(blockedResult["code"]).toBe("NETWORK_ERROR");

            // Prove worker survived the blocked cross-origin fetch and stays healthy.
            const recoveryPost = await runWorker({
                op: "post_cesr",
                url: `${remoteOrigin}/cesr-post-exposed`,
                body: '{"t":"exn","r":"/after-error"}',
                destination: OPERATOR_AID,
            });
            expect(recoveryPost).toEqual({
                ok: true,
                body: JSON.stringify({ route: "/cesr-post-exposed" }),
                attachment: EXPECTED_ATTACHMENT,
            });

            // Confirm zero traffic ever touched /_fortweb_proxy.
            expect(proxyRequests).toEqual([]);
        } finally {
            await page.evaluate(() =>
                (window as unknown as { transportHarness?: { terminate(): void } }).transportHarness?.terminate(),
            ).catch(() => {});
            await context.close();
            await new Promise<void>((resolve) => remoteServer.close(() => resolve()));
            await new Promise<void>((resolve) => appServer.close(() => resolve()));
            rmSync(tls.dir, { recursive: true, force: true });
        }
    });
});
