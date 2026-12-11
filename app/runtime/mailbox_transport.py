"""Vault-scoped transport for a registered KF mailbox."""

from __future__ import annotations

import asyncio
import json
import re
from contextlib import aclosing

MAILBOX_SUBDB = "mbxr."
DEFAULT_TOPICS = ("/credential", "/receipt", "/replay", "/reply")
FRAME_LIMIT = 2**20
POLL_TIMEOUT = 35
_SEPARATOR = re.compile(rb"\r?\n\r?\n")


class MailboxFrames:
    """Decode the KF MailboxIterable: one exact CESR text payload per event."""

    def __init__(self):
        self.buffer = bytearray()

    def feed(self, chunk):
        self.buffer.extend(chunk)
        while match := _SEPARATOR.search(self.buffer):
            if match.start() > FRAME_LIMIT:
                raise ValueError("Mailbox event exceeds size limit")
            packet = bytes(self.buffer[:match.start()])
            del self.buffer[:match.end()]
            fields = {}
            for line in packet.split(b"\n"):
                if not line or line.startswith(b":"):
                    continue
                name, sep, value = line.removesuffix(b"\r").partition(b":")
                if not sep or name not in (b"id", b"event", b"data", b"retry") or name in fields:
                    raise ValueError("Malformed mailbox event")
                fields[name] = value.removeprefix(b" ")
            if not fields.keys() - {b"retry"}:
                continue
            ordinal = fields.get(b"id", b"")
            if not (ordinal.isdigit() and len(ordinal) <= 20 and fields.get(b"event") and fields.get(b"data")):
                raise ValueError("Incomplete mailbox event")
            yield int(ordinal), fields[b"event"].decode("ascii"), fields[b"data"]
        if len(self.buffer) > FRAME_LIMIT:
            raise ValueError("Mailbox event exceeds size limit")

    def finish(self):
        if self.buffer:
            raise ValueError("Truncated mailbox event")


async def poll_frames(url, *, operator, query):
    """Post one signed mailbox query with a timeout covering the entire stream."""
    import js
    import transporting

    transporting._validate_service_url(url)
    body, attachment = transporting._split_cesr_message(query)
    controller = js.AbortController.new()
    options = js.Object.new()
    options.method = "POST"
    options.redirect = "error"
    options.signal = controller.signal
    options.headers = js.Headers.new()
    for name, value in (
        ("Content-Type", transporting.CESR_CONTENT_TYPE),
        ("Accept", "text/event-stream"),
        (transporting.CESR_ATTACHMENT_HEADER, attachment.decode("utf-8")),
        (transporting.CESR_DESTINATION_HEADER, operator),
    ):
        options.headers.set(name, value)
    options.body = body.decode("utf-8")
    reader = None
    try:
        deadline = asyncio.get_running_loop().time() + POLL_TIMEOUT
        async with asyncio.timeout_at(deadline):
            response = await js.fetch(transporting.proxy_url(url), options)
        if int(response.status) != 200:
            raise ValueError(f"Mailbox poll returned HTTP {response.status}")
        content_type = str(response.headers.get("Content-Type") or "")
        if content_type.partition(";")[0].strip().lower() != "text/event-stream" or not response.body:
            raise ValueError("Mailbox poll did not return an event stream")
        decoder = MailboxFrames()
        reader = response.body.getReader()
        while True:
            async with asyncio.timeout_at(deadline):
                result = await reader.read()
            if result.done:
                decoder.finish()
                break
            for frame in decoder.feed(bytes(result.value.to_py())):
                yield frame
    finally:
        controller.abort()
        if reader is not None:
            reader.releaseLock()


async def put_stream(url, operator, raw):
    """Deposit exact CESR text at a mailbox operator, not its admin surface."""
    import transporting

    return await transporting.post_cesr_stream(url, ims=raw, destination=operator)


def intro_stream(hab):
    from keri import kering

    stream = bytearray()
    for message in hab.db.cloneDelegation(hab.kever, gvrsn=kering.Vrsn_2_0):
        stream.extend(message)
    stream.extend(hab.replay(gvrsn=kering.Vrsn_2_0))
    return bytes(stream)


def forward_stream(hab, recipient, message, *, topic="credential"):
    """Build the canonical V2 /fwd envelope for one signed CESR frame.

    Mirrors StreamPoster.createForward without importing the desktop HIO client.
    The caller owns route authorization and freezes these bytes for retries.
    """
    from keri import kering
    from keri.core import Diger, Parser, SerderKERI, exchange
    from keri.peer.exchanging import serializeParsedSubstream

    version = kering.Vrsn_2_0
    child = SerderKERI(raw=bytes(message))
    parsed = Parser(version=version).parse(ims=bytearray(message), framed=True, processive=False)
    if not parsed or len(parsed) != 1:
        raise ValueError("Expected one forwarding payload stream")
    nest = serializeParsedSubstream(parsed[0], gvrsn=version)
    carrier = exchange(sender=hab.pre, route="/fwd", modifiers={"pre": recipient, "topic": topic},
                       attributes={"evt": Diger(ser=child.raw).qb64}, version=version,
                       gvrsn=version, kind=kering.Kinds.json)
    return bytes(hab.endorse(serder=carrier, last=False, framed=False, gvrsn=version, nests=[nest]))


def signed_query(hab, operator, topics):
    from keri import kering

    return hab.query(pre=hab.pre, src=operator, route="mbx", query={"pre": hab.pre, "topics": topics},
                     version=kering.Vrsn_2_0, gvrsn=kering.Vrsn_2_0, kind=kering.Kinds.json)


class MailboxReceiver:
    """Own at most one poll per local actor/operator. Network waits never hold lock."""

    def __init__(self, vault, accept, lock):
        self.db = vault["hby"].db
        self.store = self.db.env.open_db(MAILBOX_SUBDB)
        self.accept = accept
        self.lock = lock
        self.tasks = {}
        self.errors = {}
        self.closed = False

    @staticmethod
    def _key(hab, operator, topic, kind):
        return json.dumps([hab.pre, operator, topic, kind], separators=(",", ":")).encode()

    def next_cursor(self, hab, operator, topic):
        return int(self.db.getVal(self.store, self._key(hab, operator, topic, "cursor")) or 0)

    async def record(self, hab, operator, topic, ordinal, raw):
        """Caller holds the shared mutation lock while journaling and accepting."""
        current = self.next_cursor(hab, operator, topic)
        if ordinal < current:
            return
        if ordinal != current:
            raise ValueError(f"Mailbox ordinal {ordinal} does not match requested cursor {current}")
        pending = self._key(hab, operator, topic, "pending")
        previous = self.db.getVal(self.store, pending)
        if previous is not None and previous != raw:
            raise ValueError("Mailbox sent different data at a pending ordinal")
        if previous is None:
            self.db.setVal(self.store, pending, raw)
        await self.db.flush()
        outcome = await self.accept(hab, operator, topic, raw)
        if outcome is not True and outcome not in ("accepted", "escrowed", "rejected"):
            raise ValueError("Mailbox event not accepted; saved for retry")
        self.db.setVal(self.store, self._key(hab, operator, topic, "cursor"), str(ordinal + 1).encode())
        self.db.remVal(self.store, pending)
        await self.db.flush()

    async def recover(self, hab, operator, topics):
        await self.db.flush()
        for topic in topics:
            raw = self.db.getVal(self.store, self._key(hab, operator, topic, "pending"))
            if raw is not None:
                await self.record(hab, operator, topic, self.next_cursor(hab, operator, topic), raw)

    def start(self, hab, operator, url, topics=DEFAULT_TOPICS):
        if self.closed:
            raise RuntimeError("Mailbox receiver is closed")
        topics = tuple(dict.fromkeys(topics))
        if not topics or any(not re.fullmatch(r"/[a-z]+", topic) for topic in topics):
            raise ValueError("Invalid mailbox topics")
        key = (hab.pre, operator)
        current = self.tasks.get(key)
        if current is not None:
            if not current[2].done() and current[:2] == (url, topics):
                return
            raise ValueError("Stop the existing mailbox poll before changing its route")
        self.tasks[key] = (url, topics, asyncio.create_task(self._run(hab, operator, url, topics)))

    async def stop(self, hab, operator):
        entry = self.tasks.pop((hab.pre, operator), None)
        if entry is not None:
            entry[2].cancel()
            await asyncio.gather(entry[2], return_exceptions=True)
        self.errors.pop((hab.pre, operator), None)

    async def close(self):
        self.closed = True
        tasks = [entry[2] for entry in self.tasks.values()]
        self.tasks.clear()
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        self.errors.clear()

    async def _run(self, hab, operator, url, topics):
        introduced = None
        key = (hab.pre, operator)
        while not self.closed:
            try:
                async with self.lock:
                    await self.recover(hab, operator, topics)
                    establishment = hab.kever.lastEst
                    intro = intro_stream(hab) if introduced != establishment else None
                    query = signed_query(hab, operator, {topic: self.next_cursor(hab, operator, topic)
                                                         for topic in topics})
                if intro is not None:
                    await put_stream(url, operator, intro)
                    introduced = establishment
                    continue
                async with aclosing(poll_frames(url, operator=operator, query=query)) as stream:
                    async for ordinal, topic, raw in stream:
                        if topic not in topics:
                            raise ValueError("Mailbox responded with an unsolicited topic")
                        async with self.lock:
                            await self.record(hab, operator, topic, ordinal, raw)
                self.errors.pop(key, None)
            except TimeoutError:
                pass  # Expected for an idle subscription; renew after the retry interval.
            except Exception as exc:
                self.errors[key] = str(exc)
            await asyncio.sleep(5)
