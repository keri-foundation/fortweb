from __future__ import annotations

import asyncio
import base64
import importlib
import json
import re
import warnings
from urllib.parse import urlparse
from uuid import uuid4

import js
from pyodide.ffi import create_proxy

import ipex_wallet
import mailbox_transport
import onboarding
import runtime_packages
import transporting
import vaulting

_SYNC_PROBE = "fortweb.runtime.rpc.probe"
WORKER_ID = uuid4().hex

RuntimeFault = vaulting.RuntimeFault

warnings.filterwarnings("ignore", category=SyntaxWarning, module=r"^keri(\.|$)")
warnings.filterwarnings("ignore", category=SyntaxWarning, module=r"^hio(\.|$)")


WALLET_STORAGE_PREFIX = "fortweb-vault-"
REGISTRY_NAME = "fortweb-vault-registry-v2"
LEGACY_REGISTRY_NAME = "fortweb-vault-registry"
LEGACY_REGISTRY_STORE = "vaults."
REQUEST_KIND = "fortweb.runtime.request"
RESPONSE_KIND = "fortweb.runtime.response"
ALLOWED_METHODS = {
    "vaults.list",
    "vaults.create",
    "vaults.open",
    "vaults.close",
    "vaults.summary",
    "identifiers.list",
    "identifiers.get",
    "identifiers.create",
    "remotes.list",
    "remotes.get",
    "remotes.resolveOobi",
    "remotes.update",
    "settings.get",
    "schemas.list",
    "schemas.get",
    "schemas.setIssuer",
    "schemas.importJson",
    "credentials.reviewIssuance",
    "credentials.issue",
    "ipex.listen",
    "ipex.history",
    "ipex.send",
    "ipex.retry",
    "kf.bootstrap.get",
    "kf.onboarding.start",
    "kf.account.mailbox.get",
    "kf.account.mailbox.provision",
    "kf.account.witnesses.list",
    "kf.account.watchers.list",
    "kf.account.watchers.status",
}
DEFAULT_KF_BOOT_URL = "http://127.0.0.1:9723"
KF_STATE_KEY = "state"
KF_STATE_SUBDB = "kfst."
KF_PROXY_PREFIX = "/_fortweb_proxy"
KF_ONBOARDING_AUTH_NAMESPACE = "kf_onboarding"
KF_ONBOARDING_AUTH_ALIAS_PREFIX = "kf-onboarding"
KF_BOOTSTRAP_TIMEOUT_MS = 15_000
KF_ACCOUNT_QUERY_TIMEOUT_MS = 15_000
KF_WITNESS_REGISTRATION_TIMEOUT_MS = 30_000
KF_CESR_TIMEOUT_MS = 30_000
KF_CESR_REPLY_MESSAGE_LIMIT = 16
KF_CESR_REPLY_STEP_LIMIT = 4_096
DEFAULT_SETTINGS = {
    "tempDatastore": False,
    "storageBackend": "Browser IndexedDB via WebBaser and WebKeeper",
    "keyAlgorithm": "salty",
    "keyTier": "low",
    "witnessProfile": "Direct",
}
IOS_APP_LOCAL_ORIGIN = "app://local"
IOS_LOOPBACK_HOST = "127.0.0.1"
IOS_LOOPBACK_PREFIX = "_fortios"
IOS_LOOPBACK_NONCE_PATTERN = re.compile(r"^[A-Za-z0-9_-]{16,}$")
_MODULES = None
_REQUEST_LOCK = asyncio.Lock()
_RUNTIME_READY_TASK = None


def _origin():
    contract_origin = _runtime_contract_text(("documentOrigin",))
    if contract_origin:
        return contract_origin.rstrip("/")

    try:
        return str(js.location.origin or "")
    except Exception:
        return ""


async def _ensure_runtime_packages():
    return await runtime_packages.ensure_runtime_packages()


def _load_modules():
    global _MODULES
    if _MODULES is None:
        _MODULES = {
            "habbing": importlib.import_module("keri.app.habbing"),
            "webkeeping": importlib.import_module("keri.app.webkeeping"),
            "webbasing": importlib.import_module("keri.db.webbasing"),
            "webdbing": importlib.import_module("keri.db.webdbing"),
            "koming": importlib.import_module("keri.db.koming"),
            "oobiing": importlib.import_module("keri.app.oobiing"),
            "organizing": importlib.import_module("keri.app.organizing"),
            "eventing": importlib.import_module("keri.core.eventing"),
            "parsing": importlib.import_module("keri.core.parsing"),
            "routing": importlib.import_module("keri.core.routing"),
            "recording": importlib.import_module("keri.recording"),
            "serdering": importlib.import_module("keri.core.serdering"),
            "scheming": importlib.import_module("keri.core.scheming"),
            "kering": importlib.import_module("keri.kering"),
            "coring": importlib.import_module("keri.core.coring"),
            "exchanging": importlib.import_module("keri.peer.exchanging"),
        }
    return _MODULES


def _perf_ms():
    from js import performance
    return performance.now()


_DIAGNOSTIC_KIND = "fortweb.runtime.diagnostic"


def _config_dict():
    raw_config = importlib.import_module("polyscript").config
    config = raw_config.to_py()
    if not isinstance(config, dict):
        raise RuntimeFault("BAD_CONFIG", "PyWorker runtime configuration was invalid.")
    return config


class _WorkerStorage:
    """Adapt the PyWorker storage handle to the Keripy storage contract."""

    def __init__(self, handle):
        self._handle = handle

    def get(self, key, default=None):
        value = self._handle.get(key)
        return default if value is None else value

    def __setitem__(self, key, value):
        if not isinstance(value, str):
            raise TypeError(f"Worker storage requires string values, got {type(value)}")
        self._handle.set(key, value)

    def values(self):
        return list(self._handle.values())

    async def sync(self):
        await self._handle.sync()

    async def close(self):
        await self._handle.close()


async def _open_worker_storage(namespace):
    module = importlib.import_module("polyscript")
    return _WorkerStorage(await module.storage(f"@fortweb/{namespace}"))


def _runtime_origin_contract():
    contract = _config_dict().get("fort_runtime_origin")
    return contract if isinstance(contract, dict) else None


def _runtime_contract_text(path: tuple[str, ...], default: str = ""):
    value = _runtime_origin_contract()
    for key in path:
        if not isinstance(value, dict):
            return default
        value = value.get(key)
    if isinstance(value, str):
        return value.strip() or default
    return default


def _runtime_contract_bool(path: tuple[str, ...], default=False):
    value = _runtime_origin_contract()
    for key in path:
        if not isinstance(value, dict):
            return default
        value = value.get(key)
    return value if isinstance(value, bool) else default


def _url_scheme(value: str):
    parsed = urlparse(value)
    return parsed.scheme.lower() if parsed.scheme else ""


def _parse_runtime_contract_url(path: tuple[str, ...]):
    value = _runtime_contract_text(path)
    parsed = urlparse(value)
    if not parsed.scheme or not parsed.netloc:
        raise RuntimeFault("BAD_CONFIG", "Runtime origin contract URL was invalid.")
    if parsed.username or parsed.password or parsed.query or parsed.fragment:
        raise RuntimeFault("BAD_CONFIG", "Runtime origin contract URL included unsupported components.")
    return parsed


def _runtime_url_origin(parsed):
    try:
        port = parsed.port
    except ValueError as error:
        raise RuntimeFault("BAD_CONFIG", "Runtime origin contract port was invalid.") from error
    return parsed.scheme.lower(), (parsed.hostname or "").lower(), port


def _same_runtime_origin(left, right):
    return _runtime_url_origin(left) == _runtime_url_origin(right)


def _validate_ios_common_runtime_contract():
    if _runtime_contract_bool(("capabilities", "networkAllowed"), True):
        raise RuntimeFault("BAD_CONFIG", "iOS runtime origin contract cannot allow network bootstrap.")
    if not _runtime_contract_bool(("capabilities", "bundledAssetsOnly"), False):
        raise RuntimeFault("BAD_CONFIG", "iOS runtime origin contract must require bundled assets.")
    if _runtime_contract_bool(("capabilities", "httpsLikeAssetOrigin"), True):
        raise RuntimeFault("BAD_CONFIG", "iOS runtime origin contract HTTPS-like asset flag was invalid.")
    if _runtime_contract_bool(("capabilities", "implicitBlobOriginSafe"), True):
        raise RuntimeFault("BAD_CONFIG", "iOS runtime origin contract blob safety flag was invalid.")


def _validate_ios_app_local_runtime_contract():
    if _runtime_contract_text(("documentOrigin",)).rstrip("/") != IOS_APP_LOCAL_ORIGIN:
        raise RuntimeFault("BAD_CONFIG", "iOS app-local runtime origin contract document origin was invalid.")
    if _runtime_contract_text(("appBaseUrl",)).rstrip("/") != IOS_APP_LOCAL_ORIGIN:
        raise RuntimeFault("BAD_CONFIG", "iOS app-local runtime origin contract app base URL was invalid.")
    if _runtime_contract_text(("storage", "originPartition")).rstrip("/") != IOS_APP_LOCAL_ORIGIN:
        raise RuntimeFault("BAD_CONFIG", "iOS app-local runtime origin contract origin partition was invalid.")
    for path in (("entryUrl",), ("workerUrl",), ("configUrl",)):
        if not _runtime_contract_text(path).startswith(f"{IOS_APP_LOCAL_ORIGIN}/"):
            raise RuntimeFault("BAD_CONFIG", "iOS app-local runtime origin contract asset URL was invalid.")
    if not _runtime_contract_bool(("capabilities", "customScheme"), False):
        raise RuntimeFault("BAD_CONFIG", "iOS app-local runtime origin contract custom scheme flag was invalid.")
    _validate_ios_common_runtime_contract()


def _validate_ios_loopback_runtime_contract():
    document_origin_text = _runtime_contract_text(("documentOrigin",))
    if not document_origin_text.startswith(f"http://{IOS_LOOPBACK_HOST}:"):
        raise RuntimeFault("BAD_CONFIG", "iOS loopback runtime origin contract host was invalid.")

    document_origin = _parse_runtime_contract_url(("documentOrigin",))
    document_parts = _runtime_url_origin(document_origin)
    if document_parts[0] != "http" or document_parts[1] != IOS_LOOPBACK_HOST or not document_parts[2]:
        raise RuntimeFault("BAD_CONFIG", "iOS loopback runtime origin contract origin was invalid.")
    if document_parts[2] == 0 or document_origin.path not in ("", "/"):
        raise RuntimeFault("BAD_CONFIG", "iOS loopback runtime origin contract origin shape was invalid.")

    app_base_url = _parse_runtime_contract_url(("appBaseUrl",))
    origin_partition = _parse_runtime_contract_url(("storage", "originPartition"))
    if not _same_runtime_origin(app_base_url, document_origin):
        raise RuntimeFault("BAD_CONFIG", "iOS loopback runtime origin contract app base origin was invalid.")
    if not _same_runtime_origin(origin_partition, document_origin) or origin_partition.path not in ("", "/"):
        raise RuntimeFault("BAD_CONFIG", "iOS loopback runtime origin contract origin partition was invalid.")

    app_base_segments = [segment for segment in app_base_url.path.split("/") if segment]
    if len(app_base_segments) != 2 or app_base_segments[0] != IOS_LOOPBACK_PREFIX:
        raise RuntimeFault("BAD_CONFIG", "iOS loopback runtime origin contract path prefix was invalid.")
    nonce = app_base_segments[1]
    if not IOS_LOOPBACK_NONCE_PATTERN.fullmatch(nonce):
        raise RuntimeFault("BAD_CONFIG", "iOS loopback runtime origin contract nonce was invalid.")
    nonce_prefix = f"/{IOS_LOOPBACK_PREFIX}/{nonce}/"

    for path in (("entryUrl",), ("workerUrl",), ("configUrl",)):
        parsed = _parse_runtime_contract_url(path)
        if not _same_runtime_origin(parsed, document_origin) or not parsed.path.startswith(nonce_prefix):
            raise RuntimeFault("BAD_CONFIG", "iOS loopback runtime origin contract asset URL was invalid.")

    if _runtime_contract_bool(("capabilities", "customScheme"), True):
        raise RuntimeFault("BAD_CONFIG", "iOS loopback runtime origin contract custom scheme flag was invalid.")
    _validate_ios_common_runtime_contract()


def _runtime_contract_summary():
    contract = _runtime_origin_contract()
    if contract is None:
        return {"present": False}

    return {
        "present": True,
        "platform": str(contract.get("platform") or ""),
        "mode": str(contract.get("mode") or ""),
        "document_origin_scheme": _url_scheme(str(contract.get("documentOrigin") or "")),
        "app_base_scheme": _url_scheme(str(contract.get("appBaseUrl") or "")),
        "worker_scheme": _url_scheme(str(contract.get("workerUrl") or "")),
        "config_scheme": _url_scheme(str(contract.get("configUrl") or "")),
        "storage_namespace": _runtime_contract_text(("storage", "storageNamespace")),
    }


def _validate_runtime_origin_contract():
    contract = _runtime_origin_contract()
    if contract is None:
        emit_runtime_diagnostic("runtime_origin_contract_missing", fallback="browser_defaults")
        return

    if contract.get("schema") != "fortweb.runtime-origin.v1" or contract.get("version") != 1:
        raise RuntimeFault("BAD_CONFIG", "Runtime origin contract was invalid.")

    if _runtime_contract_text(("platform",)) == "ios-wkwebview":
        if _runtime_contract_text(("mode",)) != "bundled-offline":
            raise RuntimeFault("BAD_CONFIG", "iOS runtime origin contract mode was invalid.")
        if _runtime_contract_text(("documentOrigin",)).rstrip("/") == IOS_APP_LOCAL_ORIGIN:
            _validate_ios_app_local_runtime_contract()
        else:
            _validate_ios_loopback_runtime_contract()

    emit_runtime_diagnostic("runtime_origin_contract_present", **_runtime_contract_summary())


def emit_runtime_diagnostic(event: str, *, level: str = "info", **fields: object) -> None:
    payload = {"kind": _DIAGNOSTIC_KIND, "event": event, "level": level}
    payload.update(
        {k: v for k, v in fields.items() if v is not None and v != ""}
    )
    try:
        js.self.postMessage(json.dumps(payload))
    except Exception:
        pass


vaulting.configure_runtime(
    ensure_runtime_packages=_ensure_runtime_packages,
    load_modules=_load_modules,
    clienter_factory=transporting.BrowserClienter,
    storage_opener=_open_worker_storage,
    wallet_storage_prefix=WALLET_STORAGE_PREFIX,
    registry_name=REGISTRY_NAME,
    legacy_registry_name=LEGACY_REGISTRY_NAME,
    legacy_registry_store=LEGACY_REGISTRY_STORE,
    default_settings=DEFAULT_SETTINGS,
    kf_state_subdb=KF_STATE_SUBDB,
)
transporting.configure_runtime(
    origin=_origin,
    default_boot_url=DEFAULT_KF_BOOT_URL,
    kf_proxy_prefix=KF_PROXY_PREFIX,
    bootstrap_timeout_ms=KF_BOOTSTRAP_TIMEOUT_MS,
    cesr_timeout_ms=KF_CESR_TIMEOUT_MS,
    reply_message_limit=KF_CESR_REPLY_MESSAGE_LIMIT,
    reply_step_limit=KF_CESR_REPLY_STEP_LIMIT,
    allow_local_http=_config_dict().get("fort_wallet_service_http_local_dev") is True,
)
onboarding.configure_runtime(
    kf_state_key=KF_STATE_KEY,
    kf_state_subdb=KF_STATE_SUBDB,
    onboarding_auth_namespace=KF_ONBOARDING_AUTH_NAMESPACE,
    onboarding_auth_alias_prefix=KF_ONBOARDING_AUTH_ALIAS_PREFIX,
    account_query_timeout_ms=KF_ACCOUNT_QUERY_TIMEOUT_MS,
    witness_registration_timeout_ms=KF_WITNESS_REGISTRATION_TIMEOUT_MS,
    cesr_timeout_ms=KF_CESR_TIMEOUT_MS,
)


def _ipex_open_context(params):
    vault_id = vaulting.require_text(params.get("vaultId"), field="Vault")
    aid = vaulting.require_text(params.get("aid"), field="Local identifier")
    state = vaulting.require_open_state(vault_id)
    hby = state["hby"]
    hab = hby.habByPre(aid)
    if hab is None:
        raise RuntimeFault("NOT_FOUND", "Identifier is not in the open vault.")
    try:
        ipex_wallet.attach(hby)
    except ImportError as exc:
        raise RuntimeFault("BAD_CONFIG", "This build needs the local V2 IPEX runtime.") from exc
    return vault_id, aid, state, hby, hab


def _listen(vault_id, state, hby, hab, mailbox):
    receiver = state.get("ipex_receiver")
    if receiver is None:
        async def accept(receiving_hab, _operator, _topic, raw):
            if vaulting._STATE is not state:
                return False
            disposition = ipex_wallet.ingest(hby, receiving_hab, raw)
            if disposition == "escrowed" and (grant := ipex_wallet.anchored_grant(raw)):
                try:
                    eid, url = _ipex_mailbox_route(receiving_hab, grant.pre)
                    oobi = f"{url.rstrip('/')}/oobi/{grant.pre}/mailbox/{eid}"
                    introduction = await onboarding._read_mailbox_introduction(oobi)
                    onboarding._parse_mailbox_introduction(hby, introduction)
                    ipex_wallet.process_escrows(hby)
                    disposition = ipex_wallet.ingest(hby, receiving_hab, raw)
                except RuntimeFault:
                    # Escrow retains the signed Grant. A missing contact route must not block the inbox.
                    pass
            await hby.db.flush()
            if disposition == "accepted":
                notice = js.Object.new()
                notice.kind = "fortweb.credential.received"
                notice.vaultId, notice.aid = vault_id, receiving_hab.pre
                js.self.postMessage(notice)
            return disposition
        receiver = state["ipex_receiver"] = mailbox_transport.MailboxReceiver(state, accept, _REQUEST_LOCK)
    operator = mailbox["eid"]
    receiver.start(hab, operator, mailbox["url"], topics=("/credential",))
    state.setdefault("ipex_operators", {})[hab.pre] = operator


async def _ipex_dispatch(method, params):
    vault_id, aid, state, hby, hab = _ipex_open_context(params)
    from keri import kering

    if method == "credentials.reviewIssuance":
        return ipex_wallet.review_issuance(hab)
    if method == "credentials.issue":
        resume = params.get("resume")
        if not resume:
            schema = vaulting.require_text(params.get("schema"), field="Credential type")
            issuer = vaulting.schema_issuer(hby.db, schema)
            if issuer and issuer != aid:
                raise RuntimeFault("VALIDATION", "Use the identifier configured to issue this credential type.")
            if not issuer and params.get("enableIssuance") is not True:
                raise RuntimeFault("VALIDATION", "Enable this identifier for credential issuance first.")
        try:
            if resume or params.get("authentication") in ("registry", "anchor"):
                def check_issuer(selected_schema, new):
                    configured = vaulting.schema_issuer(hby.db, selected_schema)
                    if new and not configured and params.get("enableIssuance") is True:
                        vaulting._set_schema_issuer(hby, selected_schema, aid)
                    elif configured != aid:
                        raise ValueError("Review the identifier configured to issue this credential type.")
                result = await ipex_wallet.issue_anchored(
                    hby, hab, params, collect_receipts=onboarding.collect_credential_receipts,
                    storage_opener=_open_worker_storage, check_issuer=check_issuer,
                )
            else:
                result = {"said": ipex_wallet.issue(hby, hab, params), "status": "issued"}
        except (kering.KeriError, ValueError, TypeError) as exc:
            raise RuntimeFault("VALIDATION", str(exc)) from exc
        if not resume and not issuer and params.get("authentication", "signature") == "signature":
            vaulting._set_schema_issuer(hby, schema, aid)
        await hby.db.flush()
        return result

    mailbox = onboarding._mailbox_view(hby, onboarding._load_kf_state(hby), hab)
    if method == "ipex.listen":
        if mailbox.get("status") != "active":
            raise RuntimeFault("BAD_CONFIG", "Provision and verify this identifier's mailbox first.")
        _listen(vault_id, state, hby, hab, mailbox)
    active = state.get("ipex_receiver")

    if ipex_wallet.process_escrows(hby):
        await hby.db.flush()

    outbox = hby.db.env.open_db("ipxo.")
    operator = state.get("ipex_operators", {}).get(aid)
    messages = ipex_wallet.history(hby, hab, outbox=outbox)
    return {
        "messages": messages,
        **ipex_wallet.inventory(hby, hab, messages),
        "defaultSchemaDefinition": ipex_wallet.default_schema_definition(),
        "defaultSchemaIssuer": vaulting.schema_issuer(hby.db, ipex_wallet.default_schema()),
        "cursor": active.next_cursor(hab, operator, "/credential") if active and operator else None,
        "pollError": str(active.errors.get((aid, operator), "")) if active and operator else "",
        "mailbox": mailbox,
        "defaultSchema": ipex_wallet.default_schema(),
    }


async def _ipex_send_or_retry(method, params):
    async with _REQUEST_LOCK:
        _, aid, state, hby, hab = _ipex_open_context(params)
        outbox = hby.db.env.open_db("ipxo.")
        if method == "ipex.send":
            try:
                event, message = ipex_wallet.compose(hby, hab, params.get("action"), params)
                recipient = event.ked["ri"]
                operator, url = _ipex_mailbox_route(hab, recipient)
                wire = mailbox_transport.intro_stream(hab) + mailbox_transport.forward_stream(hab, recipient, message)
                if not ipex_wallet.record_local(hby, event, message):
                    raise ValueError("KERIpy did not accept the signed exchange.")
            except (ValueError, TypeError) as exc:
                raise RuntimeFault("VALIDATION", str(exc)) from exc
            said = event.said
            row = {
                "aid": aid,
                "recipient": recipient,
                "message": base64.b64encode(message).decode("ascii"),
                "delivery": "pending",
            }
            if params["action"] == "grant" and ipex_wallet.anchored_grant(message):
                row["anchored"] = True
        else:
            said = vaulting.require_text(params.get("said"), field="Exchange SAID")
            saved = hby.db.getVal(outbox, said.encode())
            row = json.loads(saved) if saved else None
            if not row or row["aid"] != aid:
                raise RuntimeFault("NOT_FOUND", "No saved outgoing exchange for this identifier.")
            operator, url = _ipex_mailbox_route(hab, row["recipient"])
            if "message" in row:
                message = base64.b64decode(row["message"], validate=True)
                wire = mailbox_transport.intro_stream(hab) + mailbox_transport.forward_stream(
                    hab, row["recipient"], message,
                )
            else:
                wire = base64.b64decode(row["wire"], validate=True)
            row["delivery"] = "pending"
            row.pop("error", None)

        hby.db.setVal(outbox, said.encode(), json.dumps(row).encode())
        await hby.db.flush()
        own_intro = None
        if row.get("anchored"):
            sender_operator, sender_url = _ipex_mailbox_route(hab, aid)
            if sender_operator != operator:
                own_intro = (sender_url, sender_operator, mailbox_transport.intro_stream(hab))

    send_error = None
    try:
        if own_intro:
            await mailbox_transport.put_stream(*own_intro)
        await mailbox_transport.put_stream(url, operator, wire)
    except Exception as exc:
        send_error = exc

    async with _REQUEST_LOCK:
        if vaulting._STATE is state and getattr(hby.db, "opened", True):
            row["delivery"] = "failed" if send_error is not None else "sent"
            if send_error is not None:
                row["error"] = str(send_error)
            else:
                row.pop("error", None)
            hby.db.setVal(outbox, said.encode(), json.dumps(row).encode())
            await hby.db.flush()

    if send_error is not None:
        return {"said": said, "delivery": "failed", "error": str(send_error)}
    return {"said": said, "delivery": "sent"}


def _ipex_mailbox_route(hab, recipient):
    # Only use an authorized recipient mailbox, not a witness fallback.
    roles = hab.fetchRoleUrls(cid=recipient, role="mailbox", enabled=False, allowed=True)
    for operator, schemes in roles.get("mailbox", {}).items():
        url = schemes.get("https") or schemes.get("http")
        if url:
            return operator, url
    raise RuntimeFault("BAD_CONFIG", "Resolve the recipient's published mailbox OOBI first.")


async def _create_vault_with_lock(locks, params):
    # Serialize alias checks across tabs when Web Locks are available;
    # per-vault registry keys still prevent overwrites without a lock.
    result = None
    error = None
    ran = False

    async def locked(_lock):
        nonlocal result, error, ran
        ran = True
        try:
            result = await vaulting.dispatch("vaults.create", params)
        except Exception as exc:
            error = exc

    callback = create_proxy(locked)
    try:
        try:
            await locks.request(REGISTRY_NAME, callback)
        except Exception as exc:
            if not ran and getattr(exc, "name", "") == "SecurityError":
                return await vaulting.dispatch("vaults.create", params)
            raise
    finally:
        callback.destroy()
    if error is not None:
        raise error
    return result


async def _dispatch(method: str, params: dict):
    if method in ("credentials.issue", "credentials.reviewIssuance") or method.startswith("ipex."):
        return await _ipex_dispatch(method, params)
    previous = vaulting._STATE
    try:
        if method == "vaults.create":
            locks = getattr(getattr(js, "navigator", None), "locks", None)
            if locks is not None:
                return await _create_vault_with_lock(locks, params)
        dispatch = onboarding.dispatch if method.startswith("kf.") else vaulting.dispatch
        return await dispatch(method, params)
    finally:
        # Contact and identifier edits reopen the vault and close its previous receiver.
        state = vaulting._STATE
        if state is not None and (state is not previous or method == "kf.account.mailbox.provision"):
            _listen_to_active_mailboxes(state)


def _listen_to_active_mailboxes(state):
    hby = state["hby"]
    record = onboarding._load_kf_state(hby)
    for aid in record.mailboxes:
        hab = hby.habByPre(aid)
        mailbox = onboarding._mailbox_view(hby, record, hab) if hab else {}
        if mailbox.get("status") == "active":
            ipex_wallet.attach(hby)
            _listen(state["vault"]["id"], state, hby, hab, mailbox)


def _error_payload(message_id: str, code: str, message: str):
    return json.dumps(
        {
            "id": message_id,
            "kind": RESPONSE_KIND,
            "ok": False,
            "error": {
                "code": code,
                "message": message,
            },
        }
    )


async def handle_request(raw_message):
    if raw_message == _SYNC_PROBE:
        try:
            await _ensure_runtime_ready()
            return _SYNC_PROBE
        except (RuntimeFault, vaulting.RuntimeFault) as exc:
            return json.dumps({
                "kind": "fortweb.runtime.rpc.probe.error",
                "code": exc.code,
                "message": str(exc),
            })
        except Exception:
            return json.dumps({
                "kind": "fortweb.runtime.rpc.probe.error",
                "code": "RUNTIME_ERROR",
                "message": "Runtime worker preload failed.",
            })

    try:
        request = json.loads(raw_message)
    except Exception:
        return _error_payload("invalid", "BAD_REQUEST", "Runtime request payload was not valid JSON.")

    if not isinstance(request, dict):
        return _error_payload("invalid", "BAD_REQUEST", "Runtime request payload must be an object.")

    message_id = str(request.get("id") or "invalid")
    if request.get("kind") != REQUEST_KIND:
        return _error_payload(message_id, "BAD_REQUEST", "Runtime request kind was invalid.")

    method = request.get("method")
    if not isinstance(method, str) or not method:
        return _error_payload(message_id, "BAD_REQUEST", "Runtime request method was invalid.")
    if method not in ALLOWED_METHODS:
        return _error_payload(message_id, "BAD_REQUEST", f"Runtime method '{method}' is not allowed.")

    params = request.get("params")
    if params is None and "params" not in request:
        params = {}
    if not isinstance(params, dict):
        return _error_payload(message_id, "BAD_REQUEST", "Runtime request params must be an object.")

    try:
        await _ensure_runtime_ready()
        if method in ("ipex.send", "ipex.retry"):
            result = await _ipex_send_or_retry(method, params)
        else:
            async with _REQUEST_LOCK:
                result = await _dispatch(method, params)
        return json.dumps(
            {
                "id": message_id,
                "kind": RESPONSE_KIND,
                "ok": True,
                "result": result,
            }
        )
    except (RuntimeFault, vaulting.RuntimeFault) as exc:
        return _error_payload(message_id, exc.code, str(exc))
    except Exception:
        return _error_payload(message_id, "RUNTIME_ERROR", "Runtime request failed.")


async def _preload():
    t0 = _perf_ms()
    try:
        emit_runtime_diagnostic("worker_preload_start", **_runtime_contract_summary())
        _validate_runtime_origin_contract()
        await _ensure_runtime_packages()
        _load_modules()
        package_evidence = runtime_packages.runtime_evidence((
            "hio",
            "keri",
            "pysodium",
            "keri.db.webdbing",
            "keri.db.webbasing",
            "keri.app.webkeeping",
            "keri.app.habbing",
            "keri.app.oobiing",
        ))
        emit_runtime_diagnostic(
            "worker_package_closure",
            worker_id=WORKER_ID,
            report_b64=base64.b64encode(
                json.dumps(package_evidence, sort_keys=True, separators=(",", ":")).encode("utf-8")
            ).decode("ascii"),
        )
        dur = round(_perf_ms() - t0)
        emit_runtime_diagnostic(
            "worker_preload_complete",
            duration_ms=dur,
        )
    except Exception as exc:
        emit_runtime_diagnostic(
            "worker_preload_failed",
            level="error",
            duration_ms=round(_perf_ms() - t0),
            error=str(exc),
        )
        raise


async def _ensure_runtime_ready():
    global _RUNTIME_READY_TASK

    if _RUNTIME_READY_TASK is None:
        _RUNTIME_READY_TASK = asyncio.ensure_future(_preload())
    task = _RUNTIME_READY_TASK

    try:
        await task
    except Exception:
        if _RUNTIME_READY_TASK is task:
            _RUNTIME_READY_TASK = None
        raise
    return True


__export__ = ["handle_request"]
