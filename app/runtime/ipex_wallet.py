"""Issue credentials and review IPEX exchanges in the open browser vault."""

import base64
import json
from functools import lru_cache

VERBS = ("apply", "offer", "agree", "grant", "admit", "spurn")
REPLIES = {
    "offer": ("apply",),
    "agree": ("offer",),
    "grant": ("apply", "agree"),
    "admit": ("grant",),
    "spurn": ("apply", "offer", "agree", "grant"),
}
KRAM_CONFIG = {
    "kram": {
        "enabled": True,
        "caches": {
            "~": [10_000, 300_000, 3_600_000, 86_400_000, 300_000, 3_600_000, 86_400_000],
        },
        "denials": [
            [[2, 0], "qry", ""],
            [[2, 0], "rpy", ""],
            [[2, 0], "exn", "/multisig"],
            [[2, 0], "exn", "/challenge"],
        ],
    }
}


class _StaticConfig:
    def __init__(self, data):
        self._data = data

    def get(self, human=None):
        return self._data


def warm_kevers(hby, pre=None):
    """Reload accepted key states into Kever cache because KRAM uses kevers.get()."""
    if pre is not None:
        if pre not in hby.kevers and hby.db.states.get(keys=pre) is not None:
            try:
                hby.kevers[pre]
            except KeyError:
                pass
        return

    states = getattr(getattr(hby, "db", None), "states", None)
    if states is None:
        return
    for (aid,), _ in states.getTopItemIter():
        if aid not in hby.kevers:
            try:
                hby.kevers[aid]
            except KeyError:
                continue


def enable_kram(hby):
    """Attach KRAM to the vault's Kevery and warm accepted peer key states."""
    from keri.core.kraming import Kramer

    warm_kevers(hby)
    kramer = getattr(hby.kvy, "kramer", None)
    if kramer is None or not kramer.enabled:
        hby.kvy.kramer = Kramer(
            db=hby.db,
            cf=_StaticConfig(KRAM_CONFIG),
            cues=hby.kvy.cues,
        )
    return hby.kvy.kramer


@lru_cache(maxsize=1)
def default_schema_definition():
    from keri import acdc

    return acdc.acmSchemaDefault()[1]


def default_schema():
    return default_schema_definition()["$id"]


def attach(hby):
    from keri.acdc.ipexing import IpexHandler

    enable_kram(hby)

    class VaultIpexHandler(IpexHandler):
        def verify(self, serder, *args, **kwargs):
            if serder.pvrsn.major != 2 or not ({serder.pre, serder.ked.get("ri")} & hby.prefixes):
                return False
            return super().verify(serder, *args, **kwargs)

    class Notices:
        def add(self, attrs):
            # History projects from verified exchanges, not repeatable callbacks.
            pass

    for verb in VERBS:
        route = f"/ipex/{verb}"
        if route not in hby.exc.routes:
            hby.exc.addHandler(VaultIpexHandler(route, hby, Notices()))


def _parse(hby, raw, *, local):
    from keri import kering

    hby.psr.parse(ims=bytearray(raw), framed=True, local=local, version=kering.Vrsn_2_0)


def record_local(hby, event, raw):
    enable_kram(hby)
    warm_kevers(hby, event.pre)
    _parse(hby, raw, local=True)
    return hby.exc.complete(event.said)


def process_escrows(hby):
    """Replay escrowed IPEX exchanges after new schemas or peer KELs arrive."""
    exc = getattr(hby, "exc", None)
    if exc is None:
        return False
    before = sum(1 for _ in hby.db.exns.getTopItemIter())
    warm_kevers(hby)
    exc.processEscrow()
    after = sum(1 for _ in hby.db.exns.getTopItemIter())
    return after > before


def ingest(hby, recipient, raw):
    """Verify a mailbox frame. True consumes KEL evidence without an IPEX notification."""
    from keri import kering
    from keri.core import Parser

    enable_kram(hby)
    try:
        remaining = bytearray(raw)
        frame = Parser(version=kering.Vrsn_2_0).parseOneBare(ims=remaining, processive=False)
    except Exception:
        return "rejected"
    if remaining or frame is None:
        return "rejected"
    event = frame.serder
    # Locksmith forwards the sender's KEL before the exchange on /credential.
    # Endpoint introductions and contact enrollment require an explicit wallet action.
    if event.ilk in (kering.Ilks.icp, kering.Ilks.rot, kering.Ilks.ixn, kering.Ilks.dip, kering.Ilks.drt):
        if event.pre in hby.prefixes:
            return "rejected"
        try:
            hby.psr.parseOneBare(ims=bytearray(raw), framed=True, local=False, version=kering.Vrsn_2_0)
        except (kering.KeriError, ValueError, TypeError):
            return "rejected"
        return True if hby.db.kels.getLast(keys=event.pre, on=event.sn) == event.said else "rejected"
    if event.ilk not in (kering.Ilks.xip, kering.Ilks.exn) or event.route not in {f"/ipex/{verb}" for verb in VERBS}:
        return "rejected"
    if event.ked.get("ri") != recipient.pre:
        return "rejected"
    if hby.exc.complete(event.said):
        return "accepted"

    warm_kevers(hby, event.pre)
    try:
        _parse(hby, raw, local=False)
    except (kering.KeriError, ValueError, TypeError):
        pass
    if hby.exc.complete(event.said):
        return "accepted"
    if (hby.db.epse.get((event.said,)) is not None
            or any(hby.db.emse.getTopItemIter(keys=(event.said,)))):
        return "escrowed"
    return "rejected"


def _has_issuer_anchor(nest):
    return bool(nest.sscs or any(p.qb64 == nest.serder.israid for p, _, _ in nest.ssts))


def anchored_grant(raw):
    """Identify a single issuer-anchored Grant whose native proof needs the issuer KEL."""
    from keri import kering
    from keri.core import Parser

    grant = Parser(version=kering.Vrsn_2_0).parseOne(ims=bytearray(raw), framed=True, processive=False)
    outer = grant.serder
    if outer.route != "/ipex/grant":
        return None
    if len(grant.nests) == 1:
        nest = grant.nests[0]
        if nest.serder.israid == outer.pre and _has_issuer_anchor(nest):
            return outer
    return None


def _outbox_delivery(hby, outbox, said):
    if outbox is None:
        return None
    saved = hby.db.getVal(outbox, said.encode())
    if not saved:
        return None
    try:
        row = json.loads(saved)
    except Exception:
        return None
    if not isinstance(row, dict):
        return None
    delivery = row.get("delivery")
    return delivery if isinstance(delivery, str) and delivery else "sent"


def _review_issue(event, nodes):
    """Check that the disclosed evidence represents a supported issuer-to-subject delivery."""
    if len(nodes) != 1 or event.ked["a"].get("o") != [nodes[0].serder.said]:
        return "This exchange requires a review of additional credential evidence."
    credential = nodes[0].serder
    if credential.israid != event.pre or credential.iseaid != event.ked["ri"]:
        return "This is a presentation. This wallet reviews issuance from the issuer to the subject."
    if credential.regid:
        return "Registry status must be verified through an observer before acceptance."
    if (not isinstance(credential.sad.get("a"), dict)
            or any(credential.sad.get(key) and not isinstance(credential.sad[key], dict) for key in ("r", "e"))):
        return "The complete credential values and terms are required for issuance."
    if any(key != "d" for key in (credential.sad.get("e") or {})):
        return "This credential requires supporting evidence from linked credentials."
    if event.ked["a"].get("preg") or any(event.ked["a"].get("ax") or []):
        return "This exchange requests additional registry or KEL commitments."
    return ""


def history(hby, hab, *, outbox=None):
    from keri.peer.exchanging import loadParsedNestedSubstreams

    rows = []
    for _, event in hby.db.exns.getTopItemIter():
        if (event.route or "").removeprefix("/ipex/") not in VERBS:
            continue
        recipient = event.ked.get("ri")
        if hab.pre not in (event.pre, recipient):
            continue
        nodes = (loadParsedNestedSubstreams(hby, event.said)
                 if event.route in ("/ipex/offer", "/ipex/grant") else [])
        row = {
            "said": event.said,
            "route": event.route,
            "sender": event.pre,
            "recipient": recipient,
            "prior": event.ked.get("p"),
            "message": event.ked.get("a", {}).get("m", ""),
            "stamp": event.ked.get("dt", ""),
            "plan": event.ked.get("q", {}).get("dp"),
            "credential": nodes[0].serder.sad if len(nodes) == 1 else None,
        }
        if event.route in ("/ipex/offer", "/ipex/grant"):
            row["reviewIssue"] = _review_issue(event, nodes)
            if event.route == "/ipex/grant" and len(nodes) == 1 and not row["reviewIssue"]:
                row["authentication"] = "anchor" if _has_issuer_anchor(nodes[0]) else "signature"
        if event.pre == hab.pre:
            delivery = _outbox_delivery(hby, outbox, event.said)
            if delivery is not None:
                row["delivery"] = delivery
        rows.append(row)
    return sorted(rows, key=lambda row: (row["stamp"], row["said"]))


def _peer(hby, hab, recipient):
    if not isinstance(recipient, str) or not recipient or recipient == hab.pre:
        raise ValueError("Select a known identifier other than the issuer.")
    warm_kevers(hby, recipient)
    if recipient not in hby.kevers:
        raise ValueError("Select a known identifier other than the issuer.")
    return recipient


def _object_definition(section):
    if not isinstance(section, dict):
        return None
    if section.get("type") == "object" or "properties" in section:
        return section
    for choice in section.get("oneOf", section.get("anyOf", [])):
        definition = _object_definition(choice)
        if definition is not None:
            return definition
    return None


def _schema_definition(hby, said):
    if said == default_schema():
        return default_schema_definition()
    schemer = hby.db.schema.get((said,)) if isinstance(said, str) and said else None
    if schemer is None:
        raise ValueError("Load the credential schema in this vault first.")
    return schemer.sed


def _issued_store(hby):
    return hby.db.env.open_db(b"ipxi.")


def _read_issued(saved):
    from keri.core import SerderACDC

    row = json.loads(bytes(saved))
    proof = base64.b64decode(row["proof"], validate=True)
    return SerderACDC(raw=proof), proof, row


def review_issuance(hab):
    """Read the historical witness threshold for each event before approving recovery."""
    missing = []
    for sn in range(hab.kever.sn + 1):
        event = hab.getOwnEvent(sn)[0]
        if event.estive:
            threshold = event.bner.num
        if len({sig.index for sig in hab.db.wigs.get((hab.pre, event.said))}) >= threshold:
            continue
        effects = []
        if event.estive:
            inception = event.ilk in ("icp", "dip")
            effects.append("Create identifier" if inception else "Rotate signing keys")
            effects.extend(f"Add witness {aid}" for aid in (event.backs if inception else event.adds) or [])
            effects.extend(f"Remove witness {aid}" for aid in event.cuts or [])
            effects.append(f"Witness threshold {threshold}")
            if event.delpre:
                effects.append(f"Delegator {event.delpre}")
        for seal in event.seals or []:
            effects.append(f"Commit to {json.dumps(seal, separators=(',', ':'))}")
        missing.append({"sn": sn, "said": event.said, "effect": ". ".join(effects) or "Interaction with no seals."})
    return {"tip": hab.kever.serder.said, "missing": missing}


def _approved_history(hab, approval):
    review = review_issuance(hab)
    required = [{"sn": event["sn"], "said": event["said"]} for event in review["missing"]]
    if approval is None and not required:
        return []
    if not isinstance(approval, dict) or approval.get("tip") != review["tip"] or approval.get("missing") != required:
        raise ValueError("Review the issuer's current key history and approve the exact missing witness receipts.")
    return required


def _check_request(hby, hab, prior, recipient, schema):
    if not prior:
        return
    request = _prior(hby, hab, "offer", prior)
    if request.pre != recipient or request.ked["q"]["dp"] not in ([[[schema, "/", []]]], [[[schema, "/", [""]]]]):
        raise ValueError("Review the current request before issuing to this recipient.")


def _credential(hby, hab, params, *, registry=None):
    from keri import acdc
    from keri.acdc.scheming import validateSchema
    from keri.core import Noncer
    from keri.help.helping import nowIso8601

    recipient = _peer(hby, hab, params.get("recipient"))
    schema = params.get("schema") or default_schema()
    definition = _schema_definition(hby, schema)
    if not registry and "rd" in definition.get("required", []):
        raise ValueError("This schema requires registry authentication.")
    _check_request(hby, hab, params.get("prior"), recipient, schema)
    if params.get("prior"):
        for _, saved in hby.db.getTopItemIter(_issued_store(hby)):
            existing = json.loads(bytes(saved))
            if existing.get("request") == params["prior"] and existing.get("status") == "pending":
                raise ValueError("This request has a pending issuance. Open Issued Credentials and resume it.")
    section = _object_definition(definition.get("properties", {}).get("a"))
    if section is None:
        raise ValueError("This wallet needs a schema with an expanded attribute section.")
    attributes = params.get("attributes")
    if not isinstance(attributes, dict) or {"i", "d", "u", "rd"} & attributes.keys():
        raise ValueError("Enter the credential fields. The wallet sets the subject and identifiers.")
    fields = section.get("properties", {})
    if "i" not in fields and not section.get("additionalProperties", True):
        raise ValueError("This schema cannot name the selected recipient as its subject.")
    if "rd" in section.get("required", []):
        raise ValueError("This credential type requires a presentation registry.")
    values = {"d": "", **attributes}
    for name, spec in fields.items():
        if isinstance(spec, dict) and "const" in spec:
            if name in attributes and attributes[name] != spec["const"]:
                raise ValueError(f"{name} must match the credential schema.")
            values[name] = spec["const"]
    stamp = nowIso8601()
    if "dt" in fields:
        values.setdefault("dt", stamp)
    if "u" in fields:
        values.setdefault("u", Noncer().qb64)
    properties = definition.get("properties", {})
    nonce = properties["u"].get("const", Noncer().qb64) if "u" in properties else None
    credential = acdc.acdcmap(israid=hab.pre, iseaid=recipient, uuid=nonce, regid=registry,
                              schema=None if schema == default_schema() else schema, attribute=values)
    validateSchema(credential, hby.db)
    return credential, stamp


def issue(hby, hab, params):
    """Retain one signed issuance. Delivery requires separate consent."""
    from keri import kering

    if params.get("authentication", "signature") != "signature":
        raise ValueError("Select a supported issuer authentication method.")
    credential, stamp = _credential(hby, hab, params)
    proof = hab.endorse(credential, gvrsn=kering.Vrsn_2_0)
    saved = {"stamp": stamp, "proof": base64.b64encode(proof).decode("ascii")}
    store = _issued_store(hby)
    if not hby.db.putVal(store, credential.said.encode(), json.dumps(saved).encode()):
        _, previous, row = _read_issued(hby.db.getVal(store, credential.said.encode()))
        if (previous != proof or row.get("authentication", "signature") != "signature"
                or row.get("status", "issued") != "issued"):
            raise ValueError("This credential already has different issuance evidence.")
    return credential.said


async def issue_anchored(hby, hab, params, *, collect_receipts, storage_opener, check_issuer):
    """Resume a local issuance with the exact credential, opening and KEL seal."""
    from keri import kering
    from keri.acdc import messaging, Regery, WebRegBaser
    from keri.acdc.regeventing import vetBinds
    from keri.core import Blinder, BlindState, SealSource, SerderACDC, SerderKERI, messagize

    store = _issued_store(hby)
    said = params.get("resume")
    if said:
        saved = hby.db.getVal(store, said.encode())
        if not saved:
            raise ValueError("This issuance is no longer in the wallet.")
        credential, _, row = _read_issued(saved)
        if credential.israid != hab.pre:
            raise ValueError("Select the identifier that issued this credential.")
        if row.get("status") != "pending":
            return {"said": said, "status": "issued"}
    else:
        mode = params.get("authentication")
        if mode not in ("registry", "anchor") or not hab.kever.prefixer.transferable:
            raise ValueError("This method requires a transferable issuer.")
        if hab.kever.estOnly:
            raise ValueError("This identifier requires a key rotation to anchor. Select an issuer that allows interaction events.")
        _approved_history(hab, params.get("approval"))
        rip = messaging.regcept(israid=hab.pre) if mode == "registry" else None
        credential, stamp = _credential(hby, hab, params, registry=rip.said if rip else None)
        said = credential.said
        row = {"stamp": stamp, "status": "pending", "authentication": mode,
               "proof": base64.b64encode(credential.raw).decode("ascii"), "start": hab.kever.sn,
               "startDigest": hab.kever.serder.said, "request": params.get("prior", "")}
        if rip:
            row["inception"] = rip.raw.decode()
            row["opening"] = Blinder.blind(sn=1, acdc=said, state="issued").qb64
        # Do not replace the evidence of an earlier issuance of the same SAID.
        if hby.db.getVal(store, said.encode()):
            raise ValueError("This credential is already in Issued Credentials.")
        check_issuer(params.get("schema") or default_schema(), True)
        hby.db.putVal(store, said.encode(), json.dumps(row).encode())
        await hby.db.flush()

    registry = row["authentication"] == "registry"
    if registry:
        rip = SerderACDC(raw=row["inception"].encode())
        opening = Blinder(clan=BlindState, qb64=row["opening"])
        bup = messaging.blindate(regid=rip.said, prior=rip.said, blid=opening.said, stamp=rip.stamp)
        seals = [{"i": rip.said, "s": event.sad["n"], "d": event.said} for event in (rip, bup)]
    else:
        seals = [{"d": said}]
    try:
        # A crash can persist the KEL before the pending row advances. Find its exact seals.
        anchor = next((event for event in hby.db.getEvtLastPreIter(pre=hab.pre, sn=row["start"] + 1)
                       if event.seals == seals), None)
        if anchor is None:
            if hab.kever.sn != row["start"] or hab.kever.serder.said != row.get("startDigest"):
                raise ValueError("The issuer key state changed. Review a new issuance before signing.")
            schema = credential.schema if isinstance(credential.schema, str) else credential.schema["$id"]
            check_issuer(schema, False)
            _check_request(hby, hab, row.get("request"), credential.iseaid, schema)
            for event in _approved_history(hab, params.get("approval")):
                saved_event = hab.getOwnEvent(event["sn"])[0]
                if saved_event.said != event["said"] or hab.kever.serder.said != row["startDigest"]:
                    raise ValueError("The reviewed key history changed.")
                await collect_receipts(hby, hab, saved_event, recover=True)
                await hby.db.flush()
            if hab.kever.serder.said != row["startDigest"] or review_issuance(hab)["missing"]:
                raise ValueError("Review the current key history before signing.")
            check_issuer(schema, False)
            _check_request(hby, hab, row.get("request"), credential.iseaid, schema)
            raw = hab.interact(data=seals, version=hab.kever.serder.pvrsn, gvrsn=kering.Vrsn_2_0)
            anchor = SerderKERI(raw=raw)
            await hby.db.flush()
        await collect_receipts(hby, hab, anchor)
        threshold = hab.kvy.fetchEstEvent(hab.pre, anchor.sn).bner.num
        if len({sig.index for sig in hby.db.wigs.get((hab.pre, anchor.said))}) < threshold:
            raise ValueError("Waiting for the issuer's witness receipt threshold.")
        if registry:
            baser = WebRegBaser(name=hby.name)
            await baser.reopen(storageOpener=storage_opener)
            try:
                rgy = Regery(hby=hby, baser=baser)
                reg = rgy.regs.get(rip.said) or rgy.makeRegistry(
                    name=rip.said, prefix=hab.pre, uuid=rip.sad["u"], stamp=rip.stamp,
                )
                if not reg.processEvent(bup) or reg.head.qb64 != bup.said:
                    raise ValueError("The registry update has not been accepted.")
                state = vetBinds(rip=rgy.store.seqEvent(rip.said, 0), updates=[rgy.store.seqEvent(rip.said, 1)],
                                 db=hby.db, acdc=credential, target=said, blinders=[opening])
                if state.state != "issued":
                    raise ValueError("The local registry does not verify issuance.")
            finally:
                await baser.aclose()
            proof = messagize(serder=credential, bonds=[opening.data], gvrsn=kering.Vrsn_2_0)
        else:
            proof = messagize(serder=credential, bonds=[SealSource(s=anchor.snh, d=anchor.said)],
                              gvrsn=kering.Vrsn_2_0)
        row = {"authentication": row["authentication"], "stamp": row["stamp"], "status": "issued",
               "proof": base64.b64encode(proof).decode("ascii")}
    except Exception as exc:
        row["error"] = str(exc)
    hby.db.setVal(store, said.encode(), json.dumps(row).encode())
    await hby.db.flush()
    return {"said": said, "status": row["status"], "error": row.get("error", "")}


def inventory(hby, hab, messages):
    """Derive received membership from this identifier's signed Admit of an exact Grant."""
    issued, received = {}, {}
    for _, saved in hby.db.getTopItemIter(_issued_store(hby)):
        credential, _, record = _read_issued(saved)
        if credential.israid == hab.pre:
            issued[credential.said] = {"credential": credential.sad, "stamp": record["stamp"],
                                       "authentication": record.get("authentication", "signature"),
                                       "status": record.get("status", "issued"), "error": record.get("error", ""),
                                       "sender": hab.pre, "recipient": credential.iseaid}
    by_said = {row["said"]: row for row in messages}
    for row in messages:
        credential = row["credential"]
        # Earlier wallets issued a credential while composing its Offer.
        if (credential and row["sender"] == hab.pre and credential.get("i") == hab.pre
                and row["route"] in ("/ipex/offer", "/ipex/grant")):
            issued.setdefault(credential["d"], {"credential": credential, "stamp": row["stamp"],
                                                "sender": hab.pre, "recipient": row["recipient"]})
        if row["route"] != "/ipex/admit" or row["sender"] != hab.pre:
            continue
        grant = by_said.get(row["prior"])
        if (not grant or grant["route"] != "/ipex/grant" or grant["recipient"] != hab.pre
                or row["recipient"] != grant["sender"] or not grant["credential"]):
            continue
        credential = grant["credential"]
        received.setdefault(credential["d"], {"credential": credential, "stamp": row["stamp"],
                                              "sender": grant["sender"], "recipient": hab.pre,
                                              "authentication": grant.get("authentication"),
                                              "grant": grant["said"], "admit": row["said"]})
    return {"issued": sorted(issued.values(), key=lambda item: item["stamp"], reverse=True),
            "received": sorted(received.values(), key=lambda item: item["stamp"], reverse=True)}


def _prior(hby, hab, action, said):
    prior = hby.db.exns.get((said,))
    if prior is None or prior.ked.get("ri") != hab.pre:
        raise ValueError("This exchange is not addressed to the selected identifier.")
    if prior.route.removeprefix("/ipex/") not in REPLIES.get(action, ()):
        raise ValueError("This response is not available for the prior message.")
    if action == "spurn" and prior.route == "/ipex/grant" and prior.ked.get("p"):
        raise ValueError("A Grant sent after an agreement or request cannot be declined.")
    if hby.db.erpy.get((prior.said,)) is not None:
        raise ValueError("This exchange already has a response.")
    if action != "spurn" and (prior.ked.get("a", {}).get("preg") or prior.ked.get("a", {}).get("ax", [False])[0]):
        raise ValueError("This exchange requires registry or KEL anchor evidence.")
    return prior


def _disclosure(hby, hab, recipient, prior, params):
    from keri import kering
    from keri.core import Parser
    from keri.peer.exchanging import loadParsedNestedSubstreams

    said = params.get("credentialSaid")
    if prior and prior.route == "/ipex/agree":
        offer = hby.db.exns.get((prior.ked["p"],))
        if not offer or offer.pre != hab.pre or offer.ked.get("ri") != recipient:
            raise ValueError("The issuer's offer is missing.")
        offered = offer.ked["a"].get("o", [])
        if len(offered) != 1 or (said and said != offered[0]):
            raise ValueError("Grant the credential identified by the accepted offer.")
        said = offered[0]
    else:
        offer = None
    saved = hby.db.getVal(_issued_store(hby), said.encode()) if isinstance(said, str) else None
    if not saved and not offer and said:
        # Recover the proof source for an issuance made by the earlier Offer-first wallet.
        for _, event in hby.db.exns.getTopItemIter():
            if (event.route == "/ipex/offer" and event.pre == hab.pre and event.ked.get("ri") == recipient
                    and event.ked["a"].get("o") == [said]):
                offer = event
                break
    if saved:
        credential, proof, row = _read_issued(saved)
        if row.get("status") == "pending":
            raise ValueError("Finish issuance before sharing this credential.")
        if credential.regid:
            raise ValueError("Publish the issuer registry and verify its current status with an observer before sharing.")
        nest, = Parser(version=kering.Vrsn_2_0).parse(ims=bytearray(proof), framed=True, processive=False)
        _verify_issuer(hby, nest)
    elif offer:  # Open exchange saved by an earlier wallet, before separate issuance.
        nodes = loadParsedNestedSubstreams(hby, offer.said)
        if len(nodes) != 1 or nodes[0].serder.said != said:
            raise ValueError("The offered credential is missing.")
        credential = nodes[0].serder
        if credential.israid != hab.pre or credential.iseaid != recipient or credential.regid:
            raise ValueError("The offer must identify this issuer's registry-free credential for this recipient.")
        proof = hab.endorse(credential, gvrsn=kering.Vrsn_2_0)
    else:
        raise ValueError("Select a credential issued in this vault.")
    if credential.israid != hab.pre or credential.iseaid != recipient or credential.regid:
        raise ValueError("Select this issuer's registry-free credential for this recipient.")
    schema = credential.schema
    schema = schema["$id"] if isinstance(schema, dict) else schema
    if prior and prior.route == "/ipex/apply":
        requested = prior.ked["q"]["dp"]
        if requested not in ([[[schema, "/", []]]], [[[schema, "/", [""]]]]):
            raise ValueError("Select a credential matching the request. This wallet supports a single full credential.")
    return credential, proof, schema


def _verify_issuer(hby, nest):
    handler = hby.exc.routes["/ipex/grant"]
    authenticated, _ = handler._authenticateIssuer(nest.serder, nest)
    if not authenticated:
        raise ValueError("The credential no longer has a valid issuer proof.")


def _validate_admission(hby, hab, grant):
    from keri.acdc.scheming import validateSchema
    from keri.peer.exchanging import loadParsedNestedSubstreams

    nodes = loadParsedNestedSubstreams(hby, grant.said)
    reason = _review_issue(grant, nodes)
    if reason:
        raise ValueError(reason)
    nest = nodes[0]
    credential = nest.serder
    validateSchema(credential, hby.db)
    _verify_issuer(hby, nest)


def compose(hby, hab, action, params):
    from keri.acdc import ipexing

    if action not in VERBS:
        raise ValueError("Select an available credential action.")
    message = params.get("message", "")
    if not isinstance(message, str) or len(message) > 512:
        raise ValueError("Message must be text up to 512 characters.")
    prior = _prior(hby, hab, action, params["prior"]) if params.get("prior") else None
    if prior is None and action not in ("apply", "offer", "grant"):
        raise ValueError("This response requires an incoming exchange.")
    recipient = prior.pre if prior else _peer(hby, hab, params.get("recipient"))
    if action == "apply":
        plan = params.get("plan")
        if params.get("schema"):
            schema = params["schema"]
            definition = _schema_definition(hby, schema)
            section = _object_definition(definition.get("properties", {}).get("a"))
            if ("rd" in definition.get("properties", {}) and section
                    and {"i", "rd"} <= section.get("properties", {}).keys()):
                raise ValueError("Requesting this credential requires a presentation registry.")
            plan = [[[schema, "/", []]]]
        event, attachments = ipexing.apply(hab, recipient, message, modifiers={"dp": plan})
    elif action in ("offer", "grant"):
        credential, proof, schema = _disclosure(hby, hab, recipient, prior, params)
        if action == "offer":
            event, attachments = ipexing.offer(hab, message, origin=credential, artifacts=[], recp=recipient,
                                               apply=prior, modifiers={"dp": [[[schema, "/", [""]]]]})
        else:
            link = {"apply": prior} if prior and prior.route == "/ipex/apply" else {"agree": prior}
            event, attachments = ipexing.grant(hab, recipient, message, origin=proof, **link)
    elif action == "agree":
        from keri.acdc.scheming import validateSchema
        from keri.peer.exchanging import loadParsedNestedSubstreams

        nodes = loadParsedNestedSubstreams(hby, prior.said)
        reason = _review_issue(prior, nodes)
        if reason:
            raise ValueError(reason)
        validateSchema(nodes[0].serder, hby.db)
        event, attachments = ipexing.agree(hab, message, prior)
    elif action == "admit":
        _validate_admission(hby, hab, prior)
        event, attachments = ipexing.admit(hab, message, prior)
    else:
        event, attachments = ipexing.spurn(hab, message, prior)
    return event, bytes(event.raw + attachments)
