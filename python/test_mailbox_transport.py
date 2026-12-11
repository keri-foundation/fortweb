import asyncio
import sys
import unittest
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "app" / "runtime"))
from mailbox_transport import MailboxFrames, MailboxReceiver


class Db:
    def __init__(self, records=None):
        self.data = dict(records or {})
        self.saved = dict(self.data)
        self.env = SimpleNamespace(open_db=lambda key: key)

    def getVal(self, db, key):
        return self.data.get((db, key))

    def setVal(self, db, key, val):
        self.data[db, key] = val

    def remVal(self, db, key):
        self.data.pop((db, key), None)

    async def flush(self):
        self.saved = dict(self.data)


class MailboxTest(unittest.IsolatedAsyncioTestCase):
    def test_sse_fragmented_contiguous_events_and_binary_boundary(self):
        decoder = MailboxFrames()
        self.assertEqual(list(decoder.feed(b"retry: 5000\n\nid: 0\nevent: /cred")), [])
        self.assertEqual(list(decoder.feed(
            b"ential\nretry: 5000\ndata: ABC\n\nid: 1\r\nevent: /reply\r\ndata: DEF\r\n\r\n"
        )), [(0, "/credential", b"ABC"), (1, "/reply", b"DEF")])
        decoder.finish()
        with self.assertRaises(ValueError):
            list(MailboxFrames().feed(b"x" * (2**20 + 1)))
        with self.assertRaises(ValueError):
            list(MailboxFrames().feed(b"id: 0\nevent: /credential\n\n"))

    async def test_raw_before_accept_and_resume_before_cursor(self):
        db = Db()
        hab = SimpleNamespace(pre="a")
        seen = []

        async def interrupted(*args):
            self.assertIn(b"payload", db.saved.values())
            raise RuntimeError("crash")

        r = MailboxReceiver({"hby": SimpleNamespace(db=db)}, interrupted, asyncio.Lock())
        with self.assertRaisesRegex(RuntimeError, "crash"):
            await r.record(hab, "b", "/credential", 0, b"payload")
        db2 = Db(db.saved)

        async def accept(*args):
            seen.append(args)
            return True

        r = MailboxReceiver({"hby": SimpleNamespace(db=db2)}, accept, asyncio.Lock())
        self.assertEqual(r.next_cursor(hab, "b", "/credential"), 0)
        with self.assertRaises(ValueError):
            await r.record(hab, "b", "/credential", 0, b"different")
        await r.recover(hab, "b", ("/credential",))
        await r.record(hab, "b", "/credential", 0, b"payload")
        self.assertEqual(seen, [(hab, "b", "/credential", b"payload")])
        self.assertEqual(r.next_cursor(hab, "b", "/credential"), 1)
        self.assertEqual(r.next_cursor(hab, "c", "/credential"), 0)
        self.assertEqual(r.next_cursor(SimpleNamespace(pre="other"), "b", "/credential"), 0)
        self.assertEqual(r.next_cursor(hab, "b", "/reply"), 0)
        with self.assertRaises(ValueError):
            await r.record(hab, "b", "/credential", 2, b"gap")

    async def test_close_cancels_poller_under_held_worker_lock(self):
        lock = asyncio.Lock()
        started = asyncio.Event()
        stopped = asyncio.Event()
        hab = SimpleNamespace(pre="a", kever=SimpleNamespace(lastEst="est"))

        async def accept(*args):
            self.fail("closed receiver accepted a message")

        r = MailboxReceiver({"hby": SimpleNamespace(db=Db())}, accept, lock)

        async def poll(*args):
            started.set()
            try:
                await asyncio.Future()
            finally:
                stopped.set()

        r._run = poll
        r.start(hab, "b", "http://localhost:4321")
        r.start(hab, "b", "http://localhost:4321")
        await started.wait()
        async with lock:
            await asyncio.wait_for(r.close(), timeout=1)
        self.assertTrue(stopped.is_set())

    async def test_fetch_posts_cesr_and_aborts_open_response_body(self):
        from unittest.mock import patch
        from mailbox_transport import poll_frames

        options = SimpleNamespace()
        headers = {}
        controller = SimpleNamespace(signal=object(), abort=lambda: called.append("abort"))
        called = []
        reading = asyncio.Event()

        class Reader:
            async def read(self):
                reading.set()
                await asyncio.Future()

            def releaseLock(self):
                called.append("release")

        async def fetch(url, config):
            self.assertEqual(url, "proxied")
            self.assertEqual(config.method, "POST")
            self.assertEqual(config.body, '{"query": "mbx"}')
            self.assertEqual(config.redirect, "error")
            self.assertIs(config.signal, controller.signal)
            self.assertEqual(headers["Accept"], "text/event-stream")
            self.assertEqual(headers["CESR-ATTACHMENT"], "-signature")
            self.assertEqual(headers["CESR-DESTINATION"], "op")
            return SimpleNamespace(status=200, headers={"Content-Type": "text/event-stream; charset=utf-8"},
                                   body=SimpleNamespace(getReader=Reader))

        stub_js = SimpleNamespace(AbortController=SimpleNamespace(new=lambda: controller),
                                  Object=SimpleNamespace(new=lambda: options),
                                  Headers=SimpleNamespace(new=lambda: SimpleNamespace(set=headers.__setitem__)),
                                  fetch=fetch)
        stub_transport = SimpleNamespace(_validate_service_url=lambda url: called.append(url),
                                         _split_cesr_message=lambda q: (b'{"query": "mbx"}', b"-signature"),
                                         proxy_url=lambda url: "proxied",
                                         CESR_CONTENT_TYPE="application/cesr",
                                         CESR_ATTACHMENT_HEADER="CESR-ATTACHMENT",
                                         CESR_DESTINATION_HEADER="CESR-DESTINATION")
        with patch.dict(sys.modules, js=stub_js, transporting=stub_transport):
            iterator = poll_frames("https://example.test/", operator="op", query=b"q")
            task = asyncio.create_task(anext(iterator))
            await reading.wait()
            task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await task
            self.assertEqual(called, ["https://example.test/", "abort", "release"])

    async def test_unaccepted_event_stays_pending_without_advancing(self):
        db = Db()
        hab = SimpleNamespace(pre="a")

        async def reject_without_decision(*args):
            return False

        r = MailboxReceiver({"hby": SimpleNamespace(db=db)}, reject_without_decision, asyncio.Lock())
        with self.assertRaisesRegex(ValueError, "saved for retry"):
            await r.record(hab, "b", "/credential", 0, b"unverified")
        self.assertEqual(r.next_cursor(hab, "b", "/credential"), 0)
        self.assertIn(b"unverified", db.saved.values())

    async def test_rejected_and_escrowed_events_advance_cursor_without_head_of_line_stall(self):
        db = Db()
        hab = SimpleNamespace(pre="a")
        dispositions = iter(["rejected", "escrowed", "accepted"])
        seen = []

        async def handle(_hab, _op, _topic, raw):
            seen.append(raw)
            return next(dispositions)

        r = MailboxReceiver({"hby": SimpleNamespace(db=db)}, handle, asyncio.Lock())
        await r.record(hab, "b", "/credential", 0, b"poison")
        self.assertEqual(r.next_cursor(hab, "b", "/credential"), 1)
        self.assertNotIn(b"poison", db.saved.values())

        await r.record(hab, "b", "/credential", 1, b"missing-schema")
        self.assertEqual(r.next_cursor(hab, "b", "/credential"), 2)
        self.assertNotIn(b"missing-schema", db.saved.values())

        await r.record(hab, "b", "/credential", 2, b"valid-followup")
        self.assertEqual(r.next_cursor(hab, "b", "/credential"), 3)
        self.assertEqual(seen, [b"poison", b"missing-schema", b"valid-followup"])

    async def test_send_releases_request_lock_and_retry_rewraps_frozen_message(self):
        import base64
        import importlib.util
        import json
        from unittest.mock import patch

        worker_path = Path(__file__).resolve().parents[1] / "app" / "runtime" / "wallet-worker.py"
        stub_js = SimpleNamespace(location=SimpleNamespace(origin="http://127.0.0.1:8040"),
                                  self=SimpleNamespace(postMessage=lambda _msg: None))
        stub_polyscript = SimpleNamespace(config=SimpleNamespace(to_py=lambda: {}))
        with patch.dict(sys.modules, {
            "js": stub_js,
            "polyscript": stub_polyscript,
            "pyodide.ffi": SimpleNamespace(create_proxy=None),
        }):
            spec = importlib.util.spec_from_file_location("fortweb_wallet_worker_test", worker_path)
            worker = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(worker)

        db = Db()
        db.opened = True
        hab = SimpleNamespace(
            pre="EAlice",
            fetchRoleUrls=lambda **_kw: {"mailbox": {"BMailbox": {"https": "https://mbx.test"}}},
        )
        hby = SimpleNamespace(db=db, habByPre=lambda pre: hab if pre == "EAlice" else None)
        state = {"hby": hby, "vault": {"id": "v1"}}
        started = asyncio.Event()
        release = asyncio.Event()
        sent_wires = []
        wrap_calls = 0

        def fake_forward(_hab, recipient, message):
            nonlocal wrap_calls
            wrap_calls += 1
            return f"fwd{wrap_calls}:{recipient}:".encode() + message

        async def slow_put(url, operator, wire):
            sent_wires.append((url, operator, wire))
            started.set()
            await release.wait()
            if len(sent_wires) == 1:
                raise RuntimeError("mailbox down")

        event = SimpleNamespace(said="ESaid1", ked={"ri": "EBob"})
        with patch.object(worker.vaulting, "_STATE", state), \
             patch.object(worker.vaulting, "require_open_state", return_value=state), \
             patch.object(worker.ipex_wallet, "attach", return_value=None), \
             patch.object(worker.ipex_wallet, "compose", return_value=(event, b"inner-ipex-bytes")), \
             patch.object(worker.ipex_wallet, "record_local", return_value=True), \
             patch.object(worker.mailbox_transport, "intro_stream", return_value=b"intro:"), \
             patch.object(worker.mailbox_transport, "forward_stream", side_effect=fake_forward), \
             patch.object(worker.mailbox_transport, "put_stream", side_effect=slow_put):
            task = asyncio.create_task(worker._ipex_send_or_retry(
                "ipex.send", {"vaultId": "v1", "aid": "EAlice", "action": "apply"},
            ))
            await started.wait()
            # Lock must be free while put_stream is awaiting network I/O.
            async with asyncio.timeout(1):
                async with worker._REQUEST_LOCK:
                    row_in_flight = json.loads(db.saved[("ipxo.", b"ESaid1")])
                    self.assertEqual(row_in_flight["delivery"], "pending")
                    self.assertEqual(base64.b64decode(row_in_flight["message"]), b"inner-ipex-bytes")
                    self.assertNotIn("wire", row_in_flight)
            release.set()
            failed = await task
            self.assertEqual(failed, {"said": "ESaid1", "delivery": "failed", "error": "mailbox down"})
            failed_row = json.loads(db.saved[("ipxo.", b"ESaid1")])
            self.assertEqual(failed_row["delivery"], "failed")
            self.assertIn("mailbox down", failed_row["error"])

            result = await worker._ipex_send_or_retry(
                "ipex.retry", {"vaultId": "v1", "aid": "EAlice", "said": "ESaid1"},
            )
            self.assertEqual(result, {"said": "ESaid1", "delivery": "sent"})
            sent_row = json.loads(db.saved[("ipxo.", b"ESaid1")])
            self.assertEqual(sent_row["delivery"], "sent")
            self.assertNotIn("error", sent_row)
            self.assertEqual(sent_wires[0][2], b"intro:fwd1:EBob:inner-ipex-bytes")
            self.assertEqual(sent_wires[1][2], b"intro:fwd2:EBob:inner-ipex-bytes")

    def test_native_ipex_kram_escrow_and_spurn(self):
        try:
            from datetime import datetime, timedelta, timezone
            from keri import acdc, kering
            from keri.app.habbing import openHby
            from keri.core import coring, scheming
        except ImportError as exc:
            self.skipTest(f"requires canonical native KeriPy: {exc}")

        from unittest.mock import patch
        import ipex_wallet

        v2 = kering.Vrsn_2_0
        with openHby(name="fortweb-ipex-alice", version=v2) as ahby, openHby(name="fortweb-ipex-bob", version=v2) as bhby:
            alice = ahby.makeHab(name="alice")
            bob = bhby.makeHab(name="bob")
            bhby.psr.parse(ims=bytearray(alice.msgOwnInception()), version=v2)
            ahby.psr.parse(ims=bytearray(bob.msgOwnInception()), version=v2)
            ipex_wallet.attach(ahby)
            ipex_wallet.attach(bhby)
            self.assertTrue(ahby.kvy.kramer.enabled)
            self.assertTrue(bhby.kvy.kramer.enabled)

            default_schema = ipex_wallet.default_schema()
            plan = [[[default_schema, "/", [""]]]]

            # 1. Stale 3-day-old replay must be rejected by KRAM.
            stale_dt = (datetime.now(timezone.utc) - timedelta(days=3)).isoformat()
            with patch("keri.help.helping.nowIso8601", return_value=stale_dt):
                stale_ev, stale_raw = ipex_wallet.compose(
                    ahby, alice, "apply", {"recipient": bob.pre, "plan": plan, "message": "stale"},
                )
            self.assertEqual(ipex_wallet.ingest(bhby, bob, stale_raw), "rejected")
            self.assertFalse(bhby.exc.complete(stale_ev.said))

            # 2. Message signed by rotated-away sn=0 key must be rejected by KRAM after sn=1 rotation.
            pre_rot_ev, pre_rot_raw = ipex_wallet.compose(
                ahby, alice, "apply", {"recipient": bob.pre, "plan": plan, "message": "old key"},
            )
            rot_msg = alice.rotate()
            bhby.psr.parse(ims=bytearray(rot_msg), version=v2)
            self.assertEqual(bhby.kevers[alice.pre].sn, 1)
            self.assertEqual(ipex_wallet.ingest(bhby, bob, pre_rot_raw), "rejected")
            self.assertFalse(bhby.exc.complete(pre_rot_ev.said))

            # 3. Cold kevers cache warms from states before KRAM check and accepts current-key Apply.
            fresh_ev, fresh_raw = ipex_wallet.compose(
                ahby, alice, "apply", {"recipient": bob.pre, "plan": plan, "message": "fresh"},
            )
            self.assertTrue(ipex_wallet.record_local(ahby, fresh_ev, fresh_raw))
            dict.pop(bhby.kevers, alice.pre, None)
            self.assertIsNone(dict.get(bhby.kevers, alice.pre))
            self.assertEqual(ipex_wallet.ingest(bhby, bob, fresh_raw), "accepted")
            self.assertTrue(bhby.exc.complete(fresh_ev.said))
            bob_rows = ipex_wallet.history(bhby, bob)
            self.assertEqual(bob_rows[-1]["plan"], plan)

            # 4. Malformed and wrong-recipient frames return rejected.
            self.assertEqual(ipex_wallet.ingest(bhby, bob, b"not-a-cesr-frame"), "rejected")
            self.assertEqual(ipex_wallet.ingest(ahby, alice, fresh_raw), "rejected")

            # 5. Spurn replies cleanly to an accepted Apply.
            spurn_ev, spurn_raw = ipex_wallet.compose(
                bhby, bob, "spurn", {"prior": fresh_ev.said, "message": "declined"},
            )
            self.assertTrue(ipex_wallet.record_local(bhby, spurn_ev, spurn_raw))
            self.assertEqual(ipex_wallet.ingest(ahby, alice, spurn_raw), "accepted")

            # 6. Missing custom schema escrows on ingest and resolves via process_escrows once imported.
            import copy

            _, base_schema = acdc.acmSchemaDefault()
            custom_schema = copy.deepcopy(base_schema)
            custom_schema["title"] = "Test Custom Credential"
            custom_schema["$id"] = ""
            _, custom_schema = coring.Saider.saidify(sad=custom_schema, label=coring.Saids.dollar)
            custom_said = custom_schema["$id"]
            schemer = scheming.Schemer(sed=custom_schema)
            bhby.db.schema.pin(keys=(custom_said,), val=schemer)

            custom_plan = [[[custom_said, "/", [""]]]]
            apply2_ev, apply2_raw = ipex_wallet.compose(
                ahby, alice, "apply", {"recipient": bob.pre, "plan": custom_plan, "message": "custom"},
            )
            self.assertTrue(ipex_wallet.record_local(ahby, apply2_ev, apply2_raw))
            self.assertEqual(ipex_wallet.ingest(bhby, bob, apply2_raw), "accepted")
            credential_said = ipex_wallet.issue(
                bhby, bob, {"recipient": alice.pre, "attributes": {"role": "member"}, "schema": custom_said},
            )
            offer_ev, offer_raw = ipex_wallet.compose(
                bhby, bob, "offer", {"prior": apply2_ev.said, "credentialSaid": credential_said},
            )
            self.assertTrue(ipex_wallet.record_local(bhby, offer_ev, offer_raw))
            self.assertEqual(ipex_wallet.ingest(ahby, alice, offer_raw), "escrowed")
            self.assertFalse(ahby.exc.complete(offer_ev.said))
            ahby.db.schema.pin(keys=(custom_said,), val=schemer)
            self.assertTrue(ipex_wallet.process_escrows(ahby))
            self.assertTrue(ahby.exc.complete(offer_ev.said))

    def test_native_introduction_precedes_unsolicited_grant(self):
        try:
            from keri import acdc, kering
            from keri.acdc import ipexing
            from keri.app.habbing import openHby
            from keri.app.organizing import Organizer
            from keri.core import eventing
        except ImportError as exc:
            self.skipTest(f"requires canonical native KeriPy: {exc}")

        import ipex_wallet

        version = kering.Vrsn_2_0
        with openHby(name="native-issuer", version=version) as sender, openHby(name="web-holder", version=version) as holder:
            issuer = sender.makeHab(name="issuer")
            recipient = holder.makeHab(name="holder")
            ipex_wallet.attach(holder)
            credential = acdc.acdcmap(israid=issuer.pre, iseaid=recipient.pre, attribute={"d": "", "role": "member"})
            proof = issuer.endorse(credential, gvrsn=version)
            grant, atc = ipexing.grant(issuer, recipient.pre, "Membership", origin=proof,
                                       modifiers={"dp": [[[ipex_wallet.default_schema(), "/", []]]]}, kind=kering.Kinds.json)
            wire = grant.raw + atc
            self.assertEqual(ipex_wallet.ingest(holder, recipient, wire), "rejected")
            self.assertFalse(holder.exc.complete(grant.said))

            inception = issuer.kever.serder
            damaged = eventing.messagize(inception, sigers=recipient.sign(ser=inception.raw), gvrsn=version)
            self.assertEqual(ipex_wallet.ingest(holder, recipient, damaged), "rejected")
            self.assertNotIn(issuer.pre, holder.kevers)
            # A native sender forwards each KEL event, endpoint reply and the Grant separately.
            issuer.interact()
            for frame in issuer.db.clonePreIter(pre=issuer.pre, gvrsn=version):
                self.assertIs(ipex_wallet.ingest(holder, recipient, frame), True)
            self.assertEqual(holder.kevers[issuer.pre].serder.said, issuer.kever.serder.said)
            location = issuer.makeLocScheme("https://example.test", scheme="https", version=version, gvrsn=version)
            self.assertEqual(ipex_wallet.ingest(holder, recipient, location), "rejected")
            self.assertIsNone(holder.db.locs.get((issuer.pre, "https")))
            self.assertFalse(Organizer(hby=holder).list())
            self.assertEqual(ipex_wallet.ingest(holder, recipient, wire), "accepted")
            self.assertTrue(holder.exc.complete(grant.said))
            messages = ipex_wallet.history(holder, recipient)
            self.assertFalse(ipex_wallet.inventory(holder, recipient, messages)["received"])

    async def test_review_and_resume_only_approved_witness_events(self):
        from unittest.mock import AsyncMock
        try:
            from keri import Vrsn_2_0
            from keri.app.habbing import openHby
            from keri.core import Siger
        except ImportError as exc:
            self.skipTest(f"requires canonical native KeriPy: {exc}")
        import ipex_wallet

        with openHby(name="receipt-history", version=Vrsn_2_0) as hby, openHby(name="holder", version=Vrsn_2_0) as other:
            issuer = hby.makeHab(name="issuer")
            witness = hby.makeHab(name="witness", transferable=False)
            recipient = other.makeHab(name="recipient")
            for local, peer in ((hby, recipient), (other, issuer)):
                ipex_wallet.attach(local)
                local.psr.parse(ims=bytearray(peer.replay(gvrsn=Vrsn_2_0)), version=Vrsn_2_0)

            issuer.rotate(adds=[witness.pre], toad=1)
            issuer.interact()
            hby.db.flush = AsyncMock()  # Native LMDB commits synchronously.
            def receipt(event):
                cigar, = witness.sign(ser=event.raw, indexed=False)
                hby.db.wigs.add((issuer.pre, event.said), Siger(raw=cigar.raw, index=0))

            # The tip is fully witnessed. A prior rotation still needs consent.
            receipt(issuer.kever.serder)
            review = ipex_wallet.review_issuance(issuer)
            self.assertEqual([row["sn"] for row in review["missing"]], [1])
            self.assertIn("Rotate signing keys", review["missing"][0]["effect"])
            prior, wire = ipex_wallet.compose(other, recipient, "apply",
                                              {"recipient": issuer.pre, "schema": ipex_wallet.default_schema()})
            self.assertTrue(ipex_wallet.record_local(other, prior, wire))
            self.assertEqual(ipex_wallet.ingest(hby, issuer, wire), "accepted")
            args = {"authentication": "anchor", "attributes": {"n": "A"}, "recipient": recipient.pre,
                    "schema": ipex_wallet.default_schema(), "prior": prior.said}
            calls = []
            async def collect(_hby, _hab, event, *, recover=False):
                calls.append((event.sn, recover))
                receipt(event)
            def check(_schema, new):
                if not new:
                    raise ValueError("Issuer configuration changed.")
            async def issue(params, *, check_issuer=check, who=issuer):
                return await ipex_wallet.issue_anchored(hby, who, params, collect_receipts=collect,
                                                       storage_opener=None, check_issuer=check_issuer)
            for approval in (None, {"tip": review["tip"], "missing": []}):
                with self.assertRaisesRegex(ValueError, "approve the exact missing"):
                    await issue({**args, "approval": approval})
            self.assertEqual(calls, [])
            approved = {"tip": review["tip"], "missing": [{"sn": 1, "said": review["missing"][0]["said"]}]}
            pending = await issue({**args, "approval": approved})
            self.assertEqual(pending["status"], "pending")
            self.assertEqual(issuer.kever.sn, 2)
            with self.assertRaisesRegex(ValueError, "pending issuance"):
                await issue({**args, "approval": approved})
            resumed = {"resume": pending["said"], "approval": approved}
            with self.assertRaisesRegex(ValueError, "identifier that issued"):
                await issue(resumed, who=witness)
            # Closing the request while the wallet is waiting also blocks a new anchor.
            decline, wire = ipex_wallet.compose(hby, issuer, "spurn", {"prior": prior.said})
            self.assertTrue(ipex_wallet.record_local(hby, decline, wire))
            closed = await issue(resumed, check_issuer=lambda *_: None)
            self.assertEqual(closed["status"], "pending")
            self.assertEqual(calls, [])
            self.assertEqual(issuer.kever.sn, 2)
            direct = dict(args)
            del direct["prior"]
            finished = await issue({**direct, "approval": approved}, check_issuer=lambda *_: None)
            self.assertEqual(finished["status"], "issued", finished)
            self.assertEqual(calls, [(1, True), (3, False)])
            self.assertEqual(ipex_wallet.review_issuance(issuer)["missing"], [])


    def test_native_signed_query_and_forward_wire(self):
        try:
            from keri import acdc, kering
            from keri.acdc import ipexing
            from keri.app.forwarding import ForwardHandler, StreamPoster
            from keri.app.indirecting import MailboxIterable
            from keri.app.storing import Mailboxer
            from keri.app.habbing import openHby
            from keri.core import Parser
            from keri.peer.exchanging import serializeParsedSubstream
        except ImportError as exc:
            self.skipTest(f"requires canonical native KeriPy: {exc}")

        from unittest.mock import patch
        from mailbox_transport import forward_stream, signed_query

        v2 = kering.Vrsn_2_0
        with openHby(name="fortweb-mailbox-proof", version=v2) as hby:
            sender, recipient, operator = [hby.makeHab(name=name) for name in ("sender", "recipient", "operator")]
            schema, _ = acdc.actSchemaDefault()
            serder, attachments = ipexing.apply(
                sender, recipient.pre, "disposable", modifiers={"dp": [[[schema, "/", ["a/d"]]]]},
            )
            with patch("keri.core.eventing.helping.nowIso8601", return_value="2026-01-01T00:00:00.000000+00:00"):
                native_forward, native_attachments = StreamPoster(
                    hby, recipient.pre, hab=sender, version=v2
                ).createForward(sender, {operator.pre: object()}, serder, attachments, "credential", gvrsn=v2)
                self.assertEqual(forward_stream(sender, recipient.pre, serder.raw + attachments),
                                 native_forward.raw + native_attachments)
            query, = Parser(version=v2).parse(
                ims=bytearray(signed_query(recipient, operator.pre, {"/credential": 17})),
                framed=True,
                processive=False,
            )
            self.assertEqual(query.serder.sad["r"], "mbx")
            self.assertEqual(query.serder.sad["q"]["pre"], recipient.pre)
            self.assertEqual(query.serder.sad["q"]["topics"], {"/credential": 17})
            carried, = Parser(version=v2).parse(
                ims=bytearray(native_forward.raw + native_attachments), framed=True, processive=False,
            )
            child, = carried.nests
            # A mailbox emits a nested CESR frame. Preserve the issuer's proof when reading it.
            from ipex_wallet import anchored_grant
            from keri.core import SealSource, SerderKERI, messagize
            credential = acdc.acdcmap(israid=sender.pre, iseaid=recipient.pre, attribute={"d": "", "member": True})
            anchor = SerderKERI(raw=sender.interact(data=[{"d": credential.said}]))
            proof = messagize(serder=credential, bonds=[SealSource(s=anchor.snh, d=anchor.said)], gvrsn=v2)
            grant, atc = ipexing.grant(sender, recipient.pre, "", origin=proof)
            forwarded, = Parser(version=v2).parse(
                ims=bytearray(forward_stream(sender, recipient.pre, grant.raw + atc)), framed=True, processive=False,
            )
            self.assertEqual(anchored_grant(serializeParsedSubstream(forwarded.nests[0])).said, grant.said)
            mbx = Mailboxer(name="fortweb-mailbox-wire-proof", temp=True)
            try:
                handler = ForwardHandler(hby, mbx)
                self.assertTrue(handler.verify(carried.serder, nests=carried.nests))
                handler.handle(carried.serder, nests=carried.nests)
                emitted = iter(MailboxIterable(mbx, recipient.pre, {"/credential": 0}))
                decoder = MailboxFrames()
                self.assertEqual(list(decoder.feed(next(emitted))), [])
                self.assertEqual(list(decoder.feed(next(emitted))),
                                 [(0, "/credential", bytes(serializeParsedSubstream(child)))])
                decoder.finish()
            finally:
                mbx.close(clear=True)
