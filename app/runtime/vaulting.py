from __future__ import annotations

import asyncio
import base64
from contextlib import asynccontextmanager
import json
import re
import secrets
from datetime import datetime, timezone
from urllib.parse import parse_qs, urlparse


class NullConfiger:
    def __init__(self):
        self.opened = True
        self.temp = False

    def get(self, human=None):
        return {}

    def close(self, clear=False):
        self.opened = False
        return True


class RuntimeFault(Exception):
    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code


_CONFIG: dict = {}
_STATE = None
_MAX_SCHEMA_BYTES = 256 * 1024


def configure_runtime(
    *,
    ensure_runtime_packages,
    load_modules,
    clienter_factory,
    storage_opener,
    wallet_storage_prefix: str,
    registry_name: str,
    legacy_registry_name: str,
    legacy_registry_store: str,
    default_settings: dict,
    kf_state_subdb: str,
):
    _CONFIG.clear()
    _CONFIG.update(
        ensure_runtime_packages=ensure_runtime_packages,
        load_modules=load_modules,
        clienter_factory=clienter_factory,
        storage_opener=storage_opener,
        wallet_storage_prefix=wallet_storage_prefix,
        registry_name=registry_name,
        legacy_registry_name=legacy_registry_name,
        legacy_registry_store=legacy_registry_store,
        default_settings=dict(default_settings),
        kf_state_subdb=kf_state_subdb,
    )


def load_modules():
    return _CONFIG["load_modules"]()


async def _ensure_runtime_packages():
    await _CONFIG["ensure_runtime_packages"]()


def default_settings():
    return dict(_CONFIG["default_settings"])


def now_iso():
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


def _sort_key(value):
    return (value or "").lower()


def _storage_name_for(vault_id: str):
    return f"{_CONFIG['wallet_storage_prefix']}{vault_id}"


def dg_key(pre, dig):
    if hasattr(pre, "encode"):
        pre = pre.encode("utf-8")
    if hasattr(dig, "encode"):
        dig = dig.encode("utf-8")
    return b"%s.%s" % (pre, dig)


def _coerce_vault_record(record):
    vault_id = str(record.get("id") or "").strip()
    encrypted = bool(record.get("encrypted", False))
    raw_kdf = record.get("passcodeKdf")
    return {
        "id": vault_id,
        "alias": str(record.get("alias") or "").strip() or vault_id,
        "storageName": str(record.get("storageName") or "").strip() or _storage_name_for(vault_id),
        "description": str(record.get("description") or "Browser-safe KERI vault backed by IndexedDB and a PyScript worker."),
        "runtimeMode": str(record.get("runtimeMode") or "pyodide-worker"),
        "encrypted": encrypted,
        "otpConfigured": bool(record.get("otpConfigured", record.get("hasOtp", False))),
        "createdAt": str(record.get("createdAt") or "").strip() or now_iso(),
        "passcodeKdf": dict(raw_kdf) if isinstance(raw_kdf, dict) else {},
    }


def _vault_view(record):
    return {
        "id": record["id"],
        "alias": record["alias"],
        "storageName": record["storageName"],
        "description": record["description"],
        "runtimeMode": record["runtimeMode"],
        "encrypted": record["encrypted"],
        "otpConfigured": record["otpConfigured"],
        "createdAt": record["createdAt"],
        "opened": _STATE is not None and _STATE["vault"]["id"] == record["id"],
    }


def _json_from_bytes(raw_value):
    if raw_value is None:
        return None
    return json.loads(raw_value.decode("utf-8"))


@asynccontextmanager
async def _open_registry():
    await _ensure_runtime_packages()
    storage = await _CONFIG["storage_opener"](_CONFIG["registry_name"])
    try:
        yield storage
    finally:
        if hasattr(storage, "close"):
            await storage.close()


async def _read_legacy_records():
    legacy_name = _CONFIG.get("legacy_registry_name")
    if not legacy_name:
        return {}
    await _ensure_runtime_packages()
    modules = load_modules()
    db = await modules["webdbing"].WebDBer.open(
        name=legacy_name,
        stores=[_CONFIG["legacy_registry_store"]],
        storageOpener=_CONFIG["storage_opener"],
        versioned=False,
    )
    store = db.env.open_db(_CONFIG["legacy_registry_store"])
    handle = getattr(store, "handle", None)
    try:
        records = {}
        for raw_value in store.items.values():
            raw = _json_from_bytes(raw_value)
            if not isinstance(raw, dict):
                continue
            vault_id = str(raw.get("id") or "").strip()
            if vault_id:
                records[vault_id] = raw
        return records
    finally:
        db.close(clear=False)
        if hasattr(handle, "close"):
            await handle.close()


def _all_vault_records(storage, legacy_raw):
    by_id = {vault_id: _coerce_vault_record(raw) for vault_id, raw in legacy_raw.items()}
    for raw_value in storage.values():
        raw = json.loads(raw_value) if isinstance(raw_value, str) else None
        if not isinstance(raw, dict):
            continue
        record = _coerce_vault_record(raw)
        if record["id"]:
            by_id[record["id"]] = record
    records = list(by_id.values())
    records.sort(key=lambda item: (_sort_key(item["alias"]), item["id"]))
    return records


def _prepare_bran(passcode, passcode_kdf):
    import pysodium

    password = str(passcode or "").strip().replace("-", "")
    if not password:
        raise RuntimeFault("VALIDATION", "Passcode must include a character other than a separator.")
    salt = base64.b64decode(passcode_kdf["saltB64"], validate=True)
    if passcode_kdf["algorithm"] != "argon2id13" or len(salt) != 16:
        raise ValueError("Invalid vault passcode parameters.")
    stretched = pysodium.crypto_pwhash(
        outlen=passcode_kdf["outlen"],
        passwd=password,
        salt=salt,
        opslimit=passcode_kdf["opslimit"],
        memlimit=passcode_kdf["memlimit"],
        alg=pysodium.crypto_pwhash_ALG_ARGON2ID13,
    )
    return base64.urlsafe_b64encode(stretched).decode("utf-8").rstrip("=")


def _vault_id_for_alias(alias: str, existing_ids: set[str]):
    base = re.sub(r"[^a-z0-9]+", "-", alias.lower()).strip("-") or "vault"
    candidate = f"{base}-{secrets.token_hex(6)}"
    while candidate in existing_ids:
        candidate = f"{base}-{secrets.token_hex(6)}"
    return candidate


async def _build_vault_state(record, *, bran: str = "", creating=False, storage_opener=None):
    await _ensure_runtime_packages()
    modules = load_modules()
    keeper = modules["webkeeping"].WebKeeper(name=record["storageName"])
    baser = modules["webbasing"].WebBaser(name=record["storageName"])
    kf_state_subdb = _CONFIG["kf_state_subdb"]
    if kf_state_subdb not in baser.SubDbNames:
        baser.SubDbNames = [*baser.SubDbNames, kf_state_subdb]
    baser.SubDbNames = list(dict.fromkeys([*baser.SubDbNames, "mbxr.", "ipxo.", "ipxi.", "scis."]))
    opener = storage_opener if storage_opener is not None else _CONFIG["storage_opener"]
    cf = NullConfiger()
    try:
        await keeper.reopen(storageOpener=opener)
        if record.get("encrypted") and not creating and not keeper.gbls.get("aeid"):
            raise RuntimeFault("AUTH_FAILED", "Encrypted vault key store is missing its encryption identifier.")
        await baser.reopen(storageOpener=opener)
        hby = modules["habbing"].Habery(
            name=record["storageName"],
            ks=keeper,
            db=baser,
            cf=cf,
            temp=False,
            bran=bran or None,
        )
        if getattr(hby, "kvy", None) is not None:
            try:
                import ipex_wallet
                ipex_wallet.enable_kram(hby)
            except ImportError:
                pass
    except BaseException as error:
        for store in (baser, keeper):
            try:
                await store.aclose(clear=creating)
            except BaseException as close_error:
                error.add_note(f"{type(store).__name__} cleanup failed: {close_error!r}")
        cf.close()
        raise

    return {
        "modules": modules,
        "vault": record,
        "hby": hby,
        "bran": bran,
        "kfSurfaceKeyState": {},
    }


async def close_habery(hby, *, clear: bool = False):
    """Close FortWeb browser stores and wait for persistence."""
    first_error = None
    if hby.ks:
        try:
            await hby.ks.aclose(clear=hby.ks.temp or clear)
        except Exception as error:
            first_error = error
    if hby.db:
        try:
            await hby.db.aclose(clear=hby.db.temp or clear)
        except Exception as error:
            if first_error is None:
                first_error = error
    if hby.cf:
        try:
            hby.cf.close(clear=hby.cf.temp)
        except Exception as error:
            if first_error is None:
                first_error = error

    if first_error is not None:
        raise first_error


async def open_vault_state(record, *, passcode=None, bran: str | None = None):
    global _STATE

    if _STATE is not None and _STATE["vault"]["id"] == record["id"]:
        return _STATE

    await close_state(clear=False)

    derived_bran = bran or ""
    modules = load_modules()
    try:
        if record.get("encrypted") and not derived_bran:
            if not str(passcode or "").strip():
                raise RuntimeFault("VALIDATION", "Passcode is required to open this vault.")
            derived_bran = _prepare_bran(passcode, record["passcodeKdf"])
        _STATE = await _build_vault_state(record, bran=derived_bran)
    except modules["kering"].AuthError as exc:
        raise RuntimeFault("AUTH_FAILED", str(exc) or "Passcode incorrect for this vault.") from exc
    except ValueError as exc:
        raise RuntimeFault("VALIDATION", str(exc)) from exc

    return _STATE


def require_open_state(vault_id: str | None = None):
    if _STATE is None:
        raise RuntimeFault("LOCKED", "Open a vault before calling vault operations.")
    if vault_id and _STATE["vault"]["id"] != vault_id:
        raise RuntimeFault("LOCKED", f"Vault '{vault_id}' is not open.")
    return _STATE


async def close_state(*, clear: bool = False):
    global _STATE
    if _STATE is None:
        return

    state = _STATE
    receiver = state.pop("ipex_receiver", None)
    if receiver is not None:
        await receiver.close()
    await close_habery(state["hby"], clear=clear)
    if _STATE is state:
        _STATE = None


async def persist_and_reload():
    state = require_open_state()
    vault = state["vault"]
    bran = state["bran"]
    await close_state(clear=False)
    return await open_vault_state(vault, bran=bran)


def require_text(value, *, field: str):
    text = str(value or "").strip()
    if not text:
        raise RuntimeFault("VALIDATION", f"{field} is required.")
    return text


def require_oobi_url(value):
    url = require_text(value, field="OOBI URL")
    parsed = urlparse(url)

    if parsed.scheme not in {"http", "https"} or not parsed.netloc:
        raise RuntimeFault(
            "VALIDATION",
            "OOBI URL must be an absolute http(s) URL.",
        )

    if parsed.fragment:
        raise RuntimeFault(
            "VALIDATION",
            "OOBI URL must not include a fragment.",
        )

    oobiing = load_modules()["oobiing"]
    if (parsed.path != "/oobi"
            and oobiing.OOBI_RE.fullmatch(parsed.path) is None
            and oobiing.WOOBI_RE.fullmatch(parsed.path) is None):
        raise RuntimeFault("VALIDATION", "URL must use a supported identifier OOBI route.")

    return url


def _require_vault_id(params):
    return require_text(params.get("vaultId"), field="Vault")


def _witness_oobi(hab):
    kever = hab.kever
    event = kever.serder
    if not kever.wits or not hab.db.fullyWitnessed(event):
        return ""

    receipts = hab.db.wigs.get(keys=(event.preb, event.saidb))
    receipted = {receipt.index for receipt in receipts}
    # Use the witness set at the current event, not a stale endpoint assignment.
    for index, witness in enumerate(kever.wits):
        if index not in receipted:
            continue
        for scheme in ("https", "http"):
            url = hab.fetchUrl(eid=witness, scheme=scheme)
            if not url or any(c.isspace() for c in url):
                continue
            try:
                endpoint = urlparse(url)
                port = endpoint.port
            except ValueError:
                continue
            if (endpoint.scheme == scheme and endpoint.hostname
                    and port != 0 and endpoint.username is None
                    and endpoint.path in ("", "/") and not endpoint.params
                    and not endpoint.query and not endpoint.fragment):
                return f"{scheme}://{endpoint.netloc}/oobi/{hab.pre}/witness/{witness}"
    return ""


def _identifier_record(hab):
    witness_count = len(hab.kever.wits)
    if witness_count == 0:
        witness_summary = "No witnesses"
        status = "Local"
        status_tone = "info"
    elif witness_count == 1:
        witness_summary = "1 witness"
        status = "Witnessed"
        status_tone = "success"
    else:
        witness_summary = f"{witness_count} witnesses"
        status = "Witnessed"
        status_tone = "success"

    return {
        "aid": hab.pre,
        "alias": hab.name,
        "prefix": hab.pre,
        "sequenceNumber": hab.kever.sn,
        "witnessCount": witness_count,
        "witnessSummary": witness_summary,
        "status": status,
        "statusTone": status_tone,
        "kelEvents": hab.kever.sn + 1,
        "lastEventDigest": hab.kever.serder.said,
        "oobi": _witness_oobi(hab),
        "witnesses": [{"alias": wit, "status": "Configured"} for wit in hab.kever.wits],
    }


def _list_identifier_records(hby):
    records = []
    for pre in hby.prefixes:
        hab = hby.habByPre(pre)
        if hab is None or hby.habByName(hab.name) is not hab:
            continue
        records.append(_identifier_record(hab))

    records.sort(key=lambda item: (_sort_key(item["alias"]), item["aid"]))
    return records


def _get_identifier_record(hby, aid: str):
    hab = hby.habByPre(aid)
    if hab is None or hby.habByName(hab.name) is not hab:
        raise RuntimeFault("NOT_FOUND", f"Identifier '{aid}' was not found.")
    return _identifier_record(hab)


def _dedupe(values):
    seen = set()
    ordered = []
    for value in values:
        if not value or value in seen:
            continue
        seen.add(value)
        ordered.append(value)
    return ordered


def _remote_roles(hby, aid: str, oobi: str):
    roles = []

    if oobi:
        try:
            query_roles = parse_qs(urlparse(oobi).query).get("tag", [])
            roles.extend(str(tag).strip().replace("-", " ").title() for tag in query_roles)
        except Exception:
            pass

    ends = getattr(hby.db, "ends", None)
    if ends is not None:
        try:
            for (cid, role, eid), end in ends.getItemIter():
                if eid != aid or not getattr(end, "allowed", False):
                    continue
                roles.append(str(role).strip().replace("-", " ").title())
        except Exception:
            pass

    return _dedupe(roles)


def _remote_mailboxes(hby, aid: str):
    mailboxes = []
    ends = getattr(hby.db, "ends", None)
    if ends is None:
        return mailboxes

    try:
        for (cid, role, eid), end in ends.getItemIter():
            if eid != aid or not getattr(end, "allowed", False):
                continue
            if str(role).strip().lower() == "mailbox":
                mailboxes.append(cid)
    except Exception:
        return []

    return _dedupe(mailboxes)


def _remote_verification_count(hby, aid: str):
    reps = getattr(hby.db, "reps", None)
    if reps is None:
        return 0

    try:
        return reps.cnt(keys=(aid,))
    except Exception:
        return 0


def _remote_keystate_updated_at(hby, oobi: str):
    if not oobi:
        return ""

    try:
        roobi = hby.db.roobi.get(keys=(oobi,))
    except Exception:
        return ""

    return str(getattr(roobi, "date", "") or "")


def _remote_record(hby, contact):
    aid = contact["id"]
    kever = hby.kevers[aid] if aid in hby.kevers else None
    alias = contact.get("alias") or aid[:12]
    oobi = contact.get("oobi", "")
    roles = _remote_roles(hby, aid, oobi)
    transferable = bool(kever.transferable) if kever is not None else False

    return {
        "aid": aid,
        "id": aid,
        "alias": alias,
        "prefix": aid,
        "oobi": oobi,
        "company": contact.get("company", ""),
        "org": contact.get("org", ""),
        "note": contact.get("note", ""),
        "sequenceNumber": kever.sn if kever is not None else None,
        "transferable": transferable,
        "transferability": "Transferable" if transferable else "Non-transferable",
        "roles": roles,
        "rolesLabel": ", ".join(roles) if roles else "No roles",
        "status": "Resolved" if kever is not None else "Stored",
        "statusTone": "success" if kever is not None else "info",
    }


def _is_local_identifier(hby, aid: str):
    return hby.habByPre(aid) is not None


def _has_remote_oobi(contact):
    return bool(str(contact.get("oobi") or "").strip())


def _list_remote_contacts(hby, organizer):
    contacts = []
    for contact in organizer.list():
        aid = str(contact.get("id") or "").strip()
        if not aid or _is_local_identifier(hby, aid) or not _has_remote_oobi(contact):
            continue
        contacts.append(contact)
    return contacts


def remote_contacts_by_aid(hby, organizer):
    return {contact["id"]: dict(contact) for contact in _list_remote_contacts(hby, organizer)}


def find_remote_contact_by_oobi(hby, organizer, url: str):
    for contact in _list_remote_contacts(hby, organizer):
        if str(contact.get("oobi") or "").strip() == url:
            return dict(contact)
    return None


def restore_contact(organizer, aid: str, snapshot):
    if snapshot is None:
        organizer.rem(aid)
        return

    organizer.replace(
        aid,
        {field: value for field, value in snapshot.items() if field != "id"},
    )


def clear_oobi_tracking(hby, url: str):
    for store_name in ("oobis", "coobi", "eoobi", "roobi", "moobi"):
        store = getattr(hby.db, store_name, None)
        if store is None:
            continue
        try:
            store.rem(keys=(url,))
        except Exception:
            continue


def _require_remote_contact(
    hby,
    organizer,
    aid: str,
    *,
    require_oobi: bool = False,
    local_code: str = "NOT_FOUND",
    missing_oobi_code: str = "NOT_FOUND",
):
    if _is_local_identifier(hby, aid):
        if local_code == "CONFLICT":
            raise RuntimeFault(
                "CONFLICT",
                "Local identifiers cannot be managed through remotes.",
            )
        raise RuntimeFault("NOT_FOUND", f"Remote identifier '{aid}' was not found.")

    contact = organizer.get(aid)
    if contact is None:
        raise RuntimeFault("NOT_FOUND", f"Remote identifier '{aid}' was not found.")

    if require_oobi and not _has_remote_oobi(contact):
        if missing_oobi_code == "CONFLICT":
            raise RuntimeFault(
                "CONFLICT",
                "Connect the remote identifier by OOBI before editing its metadata.",
            )
        raise RuntimeFault(
            "NOT_FOUND",
            f"Remote identifier '{aid}' was not found.",
        )

    return contact


def _remote_detail_record(hby, organizer, aid: str):
    contact = _require_remote_contact(hby, organizer, aid, require_oobi=True)
    record = _remote_record(hby, contact)
    kever = hby.kevers[aid] if aid in hby.kevers else None
    record.update(
        {
            "lastEventDigest": kever.serder.said if kever is not None else "",
            "kelEvents": (kever.sn + 1) if kever is not None else 0,
            "keystateUpdatedAt": _remote_keystate_updated_at(hby, record["oobi"]),
            "mailboxes": _remote_mailboxes(hby, aid),
            "verificationCount": _remote_verification_count(hby, aid),
            "verifications": [],
        }
    )
    return record


def _list_remote_records(hby, organizer):
    records = [_remote_record(hby, contact) for contact in _list_remote_contacts(hby, organizer)]
    records.sort(key=lambda item: (_sort_key(item["alias"]), item["aid"]))
    return records


def _get_remote_record(hby, organizer, aid: str):
    return _remote_detail_record(hby, organizer, aid)


async def await_resolution(hby, oobiery, url: str, *, expected_aid: str = ""):
    modules = load_modules()
    oobiing = modules["oobiing"]
    loop = asyncio.get_running_loop()
    deadline = loop.time() + 10.0

    while loop.time() < deadline:
        oobiery.processFlows()
        if (roobi := hby.db.roobi.get(keys=(url,))) is not None:
            if roobi.state != oobiing.Result.resolved:
                raise RuntimeFault("RUNTIME_ERROR", f"OOBI resolution failed for {url}.")
            return roobi
        if expected_aid and expected_aid in hby.kevers:
            roobi = modules["recording"].OobiRecord(
                cid=expected_aid,
                date=oobiing.nowIso8601(),
                state=oobiing.Result.resolved,
            )
            hby.db.roobi.put(keys=(url,), val=roobi)
            return roobi
        await asyncio.sleep(0.05)

    roobi = hby.db.roobi.get(keys=(url,))
    coobi = hby.db.coobi.get(keys=(url,))
    eoobi = hby.db.eoobi.get(keys=(url,))
    moobi = hby.db.moobi.get(keys=(url,))
    detail = (
        f"roobi={getattr(roobi, 'state', '-')}"
        f" coobi={coobi is not None}"
        f" eoobi={eoobi is not None}"
        f" moobi={moobi is not None}"
        f" expected_aid_known={bool(expected_aid and expected_aid in hby.kevers)}"
    )
    if moobi is not None and getattr(moobi, "urls", None):
        detail = f"{detail} moobi_urls={list(moobi.urls)}"

    raise RuntimeFault("TIMEOUT", f"Timed out resolving OOBI '{url}'. {detail}")


def pick_oobi(raw: dict):
    oobis = raw.get("oobis")
    if isinstance(oobis, list):
        for item in oobis:
            if isinstance(item, str) and item:
                return item
    value = raw.get("oobi", "")
    return str(value or "").strip()


def _vault_summary(state):
    hby = state["hby"]
    organizer = state["modules"]["organizing"].Organizer(hby=hby)
    vault = state["vault"]
    remote_count = len(_list_remote_records(hby, organizer))
    return {
        "vault": {
            **_vault_view(vault),
            "opened": True,
            "identifierCount": len(_list_identifier_records(hby)),
            "remoteCount": remote_count,
            "contactCount": remote_count,
            "storageBackend": _CONFIG["default_settings"]["storageBackend"],
            "runtimeStatus": "Browser vault worker open over WebBaser and WebKeeper.",
        }
    }


def schema_issuer(db, said):
    value = db.getVal(db.env.open_db("scis."), said.encode())
    return bytes(value).decode() if value else ""


def _set_schema_issuer(hby, said, issuer):
    if not isinstance(issuer, str) or (issuer and hby.habByPre(issuer) is None):
        raise RuntimeFault("VALIDATION", "Select a local issuer for this schema.")
    hby.db.setVal(hby.db.env.open_db("scis."), said.encode(), issuer.encode())


def _schema_summary(db, schemer):
    summary = {"said": schemer.said, "title": schemer.sed.get("title", "")}
    for field in ("version", "description"):
        if field in schemer.sed:
            summary[field] = schemer.sed[field]
    issuer = schema_issuer(db, schemer.said)
    if issuer:
        summary["issuer"] = issuer
    return summary


def _unique_schema_members(pairs):
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError("Duplicate schema member")
    return result


def _reject_json_constant(value):
    raise ValueError(f"Invalid JSON constant: {value}")


async def _dispatch_schema(method, params, state):
    db = state["hby"].db
    catalog = db.schema
    if method == "schemas.list":
        summaries = [_schema_summary(db, schemer) for _, schemer in catalog.getTopItemIter()]
        return {"schemas": sorted(summaries, key=lambda item: (_sort_key(item["title"]), item["said"]))}

    if method in ("schemas.get", "schemas.setIssuer"):
        said = require_text(params.get("said"), field="Schema SAID")
        schemer = catalog.get((said,))
        if schemer is None:
            raise RuntimeFault("NOT_FOUND", "Schema was not found in this vault.")
        if method == "schemas.setIssuer":
            _set_schema_issuer(state["hby"], said, params.get("issuer"))
            await db.flush()
    else:  # schemas.importJson
        document = params.get("document")
        too_large = "Schema document must be 256 KiB or smaller."
        if not isinstance(document, str):
            raise RuntimeFault("VALIDATION", "Schema document must be JSON text.")
        if len(document) > _MAX_SCHEMA_BYTES:
            raise RuntimeFault("VALIDATION", too_large)
        modules = state["modules"]
        try:
            raw = document.encode("utf-8")
            if len(raw) > _MAX_SCHEMA_BYTES:
                raise RuntimeFault("VALIDATION", too_large)
            parsed = json.loads(document, object_pairs_hook=_unique_schema_members,
                                parse_constant=_reject_json_constant)
            if not isinstance(parsed, dict) or not isinstance(parsed.get("$id"), str):
                raise ValueError("A schema must have a declared SAID.")
            # The raw constructor verifies the declared SAID instead of replacing it.
            # Schemer also checks the JSON schema itself; no schema references are fetched.
            schemer = modules["scheming"].Schemer(raw=raw)
        except (modules["kering"].KeriError, ValueError, TypeError, RecursionError) as exc:
            raise RuntimeFault("VALIDATION", "Schema must be valid JSON Schema with a matching SAID.") from exc

        if "issuer" in params:
            _set_schema_issuer(state["hby"], schemer.said, params["issuer"])
        catalog.put((schemer.said,), schemer)
        try:
            import ipex_wallet
            ipex_wallet.process_escrows(state["hby"])
        except ImportError:
            pass
        await db.flush()

    return {"schema": {**_schema_summary(db, schemer), "definition": schemer.sed}}


async def dispatch(method: str, params: dict):
    if method == "vaults.list":
        legacy_raw = await _read_legacy_records()
        async with _open_registry() as storage:
            records = _all_vault_records(storage, legacy_raw)
        return {"vaults": [_vault_view(record) for record in records]}

    if method == "vaults.create":
        alias = require_text(params.get("name"), field="Vault name")
        passcode = str(params.get("passcode") or "")
        encrypted = bool(passcode)
        legacy_raw = await _read_legacy_records()
        async with _open_registry() as storage:
            existing = _all_vault_records(storage, legacy_raw)
            if any(_sort_key(record["alias"]) == _sort_key(alias) for record in existing):
                raise RuntimeFault("CONFLICT", f"Vault '{alias}' already exists.")

            vault_id = _vault_id_for_alias(alias, {record["id"] for record in existing})
            record = {
                "id": vault_id,
                "alias": alias,
                # An interrupted create must not reuse a partially written keeper.
                "storageName": _storage_name_for(secrets.token_hex(16)),
                "encrypted": encrypted,
                "createdAt": now_iso(),
            }
            bran = ""
            if encrypted:
                record["passcodeKdf"] = {
                    "algorithm": "argon2id13",
                    "saltB64": base64.b64encode(secrets.token_bytes(16)).decode("ascii"),
                    "opslimit": 2,
                    "memlimit": 67_108_864,
                    "outlen": 16,
                }
                bran = _prepare_bran(passcode, record["passcodeKdf"])

            temp_state = await _build_vault_state(record, bran=bran, creating=True)
            await close_habery(temp_state["hby"], clear=False)

            storage[record["id"]] = json.dumps(record, separators=(",", ":"), sort_keys=True)
            await storage.sync()
            return {"vault": _vault_view(_coerce_vault_record(record))}

    if method == "vaults.open":
        vault_id = _require_vault_id(params)
        async with _open_registry() as storage:
            raw_v2 = storage.get(vault_id)
        from_legacy = False
        if isinstance(raw_v2, str):
            raw = json.loads(raw_v2)
            if not isinstance(raw, dict):
                raw = None
        else:
            from_legacy = True
            raw = (await _read_legacy_records()).get(vault_id)
        if raw is None:
            raise RuntimeFault("NOT_FOUND", f"Vault '{vault_id}' was not found.")
        record = _coerce_vault_record(raw)
        if record["encrypted"] and (from_legacy or "rootSalt" in raw or "saltB64" not in record["passcodeKdf"]):
            raise RuntimeFault(
                "LEGACY_VAULT",
                "This encrypted vault uses an older storage format. Its data is intact. "
                "Use the original FortWeb version to access its identifiers, or create a new vault for new identifiers.",
            )
        state = await open_vault_state(record, passcode=params.get("passcode"))
        return _vault_summary(state)

    if method == "vaults.close":
        vault_id = _require_vault_id(params)
        require_open_state(vault_id)
        await close_state(clear=False)
        return {"vault": {"id": vault_id, "opened": False}}

    if method == "vaults.summary":
        state = require_open_state(_require_vault_id(params))
        return _vault_summary(state)

    if method == "settings.get":
        vault_id = params.get("vaultId")
        if vault_id is None or not str(vault_id).strip():
            return {
                "settings": {
                    **default_settings(),
                    "runtimeStatus": "Browser vault worker open over WebBaser and WebKeeper.",
                }
            }

    state = require_open_state(_require_vault_id(params))
    if method == "settings.get":
        return {
            "settings": {
                **default_settings(),
                "runtimeStatus": "Browser vault worker open over WebBaser and WebKeeper.",
            }
        }

    if method in {"schemas.list", "schemas.get", "schemas.importJson", "schemas.setIssuer"}:
        return await _dispatch_schema(method, params, state)

    modules = state["modules"]
    hby = state["hby"]
    organizer = modules["organizing"].Organizer(hby=hby)

    if method == "identifiers.list":
        return {"identifiers": _list_identifier_records(hby)}

    if method == "identifiers.get":
        aid = require_text(params.get("aid"), field="Identifier")
        return {"identifier": _get_identifier_record(hby, aid)}

    if method == "identifiers.create":
        alias = require_text(params.get("alias"), field="Identifier alias")
        if hby.habByName(alias) is not None:
            raise RuntimeFault("CONFLICT", f"Identifier alias '{alias}' already exists.")

        hby.makeHab(name=alias, icount=1, isith="1", ncount=1, nsith="1")
        reopened = await persist_and_reload()
        return {
            "identifier": _get_identifier_record(reopened["hby"], reopened["hby"].habByName(alias).pre),
        }

    if method == "remotes.list":
        return {"remotes": _list_remote_records(hby, organizer)}

    if method == "remotes.get":
        aid = require_text(params.get("aid"), field="Remote identifier")
        return {"remote": _get_remote_record(hby, organizer, aid)}

    if method == "remotes.update":
        aid = require_text(params.get("aid"), field="Remote identifier")
        patch = params.get("patch") or {}
        if not isinstance(patch, dict):
            raise RuntimeFault("BAD_REQUEST", "Remote update patch must be an object.")
        if "oobi" in patch:
            raise RuntimeFault(
                "BAD_REQUEST",
                "Remote OOBI changes must go through remotes.resolveOobi.",
            )

        disallowed_fields = sorted(set(patch.keys()) - {"alias", "company", "org", "note"})
        if disallowed_fields:
            raise RuntimeFault(
                "BAD_REQUEST",
                "Only remote metadata fields alias, company, org, and note can be updated.",
            )

        _require_remote_contact(
            hby,
            organizer,
            aid,
            require_oobi=True,
            local_code="CONFLICT",
            missing_oobi_code="CONFLICT",
        )
        current_remote = _get_remote_record(hby, organizer, aid)

        cleaned = {}
        for field in ("alias", "company", "org", "note"):
            if field not in patch:
                continue
            value = str(patch[field] or "").strip()
            if field == "alias" and not value:
                raise RuntimeFault("VALIDATION", "Remote alias is required.")
            cleaned[field] = value

        if not cleaned:
            raise RuntimeFault("VALIDATION", "No remote fields were provided.")

        organizer.update(aid, cleaned)
        reopened = await persist_and_reload()
        reopened_organizer = reopened["modules"]["organizing"].Organizer(hby=reopened["hby"])
        remote = _get_remote_record(reopened["hby"], reopened_organizer, aid)
        if remote["aid"] != current_remote["aid"] or remote["oobi"] != current_remote["oobi"]:
            raise RuntimeFault("CONFLICT", "Remote identity state changed during metadata update.")
        return {"remote": remote}

    if method == "remotes.resolveOobi":
        url = require_oobi_url(params.get("url"))
        alias = str(params.get("alias") or "").strip()
        existing_remote = find_remote_contact_by_oobi(hby, organizer, url)
        if existing_remote is not None:
            raise RuntimeFault(
                "CONFLICT",
                "OOBI is already connected. Use remote edit for metadata changes.",
            )

        remote_contacts_before = remote_contacts_by_aid(hby, organizer)
        clear_oobi_tracking(hby, url)

        oobi_record = modules["recording"].OobiRecord(date=modules["oobiing"].nowIso8601())
        if alias:
            oobi_record.oobialias = alias

        resolved_aid = None
        hby.db.oobis.pin(keys=(url,), val=oobi_record)
        try:
            roobi = await await_resolution(
                hby,
                modules["oobiing"].Oobiery(
                    hby=hby,
                    clienter=_CONFIG["clienter_factory"](),
                ),
                url,
            )
            resolved_aid = roobi.cid
            if _is_local_identifier(hby, resolved_aid):
                raise RuntimeFault(
                    "CONFLICT",
                    "OOBI connect cannot add a local identifier to remotes.",
                )
            if resolved_aid in remote_contacts_before:
                raise RuntimeFault(
                    "CONFLICT",
                    "OOBI is already connected to a stored remote identifier.",
                )

            update = {"oobi": url}
            if alias:
                update["alias"] = alias
            organizer.update(resolved_aid, update)
            try:
                import ipex_wallet
                ipex_wallet.process_escrows(hby)
            except ImportError:
                pass

            reopened = await persist_and_reload()
            reopened_organizer = reopened["modules"]["organizing"].Organizer(hby=reopened["hby"])
            return {
                "remote": _get_remote_record(reopened["hby"], reopened_organizer, resolved_aid),
            }
        except RuntimeFault:
            if resolved_aid is not None:
                restore_contact(organizer, resolved_aid, remote_contacts_before.get(resolved_aid))
            clear_oobi_tracking(hby, url)
            raise

    raise RuntimeFault("BAD_REQUEST", f"Runtime method '{method}' is not allowed.")
