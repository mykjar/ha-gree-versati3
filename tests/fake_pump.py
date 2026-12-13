"""A fake Versati pump on the far side of the client's UDP socket.

It speaks the wire protocol with its own crypto, so client tests check what
actually goes over the network rather than the client's own view of it.
Plug it in with ``GreeVersatiProtocolClient(..., socket_factory=pump.socket)``.
"""

from __future__ import annotations

import asyncio
import base64
import json
from collections.abc import Callable
from typing import Any

from Crypto.Cipher import AES
from Crypto.Util.Padding import pad, unpad

ECB = "ECB"
GCM = "GCM"
GCM_NONCE = b"\x54\x40\x78\x44\x49\x67\x5a\x51\x6c\x5e\x63\x13"
GCM_AAD = b"qualcomm-test"

PUMP_IP = "192.0.2.10"
MOVED_IP = "192.0.2.11"
PUMP_PORT = 7000
BROADCAST = ("255.255.255.255", PUMP_PORT)
FOREIGN_IP = "192.0.2.99"
DEVICE_ID = "502cc62fc0be"
OTHER_DEVICE_ID = "f4911e000001"
KEY = "1234567890abcdef"
# Every Gree device seals its answer to a scan with this key, not its own.
GENERIC_KEY = "a3K8Bx%2r8Y7#xDh"
SCAN = b'{"t":"scan"}'

Address = tuple[str, int]
Datagram = tuple[bytes, Address]
Request = tuple[str, dict[str, Any]]


def _b64(data: bytes) -> str:
    return base64.b64encode(data).decode("ascii")


def _gcm() -> Any:
    gcm = AES.new(KEY.encode(), AES.MODE_GCM, nonce=GCM_NONCE)
    gcm.update(GCM_AAD)
    return gcm


def _ecb() -> Any:
    return AES.new(KEY.encode(), AES.MODE_ECB)


def seal(payload: dict[str, Any], *, encryption: str = ECB) -> bytes:
    """Return a datagram carrying ``payload`` encrypted the way a pump does it."""
    raw = json.dumps(payload).encode()
    envelope: dict[str, Any] = {"t": "pack", "i": 1, "uid": 0, "cid": DEVICE_ID, "tcid": ""}
    if encryption == GCM:
        packed, tag = _gcm().encrypt_and_digest(raw)
        envelope["pack"] = _b64(packed)
        envelope["tag"] = _b64(tag)
    else:
        envelope["pack"] = _b64(_ecb().encrypt(pad(raw, AES.block_size)))
    return json.dumps(envelope).encode()


def scan_reply(device_id: str = DEVICE_ID, *, cid_in_envelope: bool = True) -> bytes:
    """Return a device's answer to a scan, sealed with the generic key.

    Some firmware leaves the envelope's ``cid`` empty: then only the sealed
    ``mac`` says which device answered.
    """
    body = {"t": "dev", "cid": device_id, "mac": device_id, "name": "", "ver": "V1.0"}
    sealed = AES.new(GENERIC_KEY.encode(), AES.MODE_ECB).encrypt(
        pad(json.dumps(body).encode(), AES.block_size)
    )
    envelope = {
        "t": "pack",
        "i": 1,
        "uid": 0,
        "cid": device_id if cid_in_envelope else "",
        "tcid": "",
        "pack": _b64(sealed),
    }
    return json.dumps(envelope).encode()


def plaintext(payload: dict[str, Any]) -> bytes:
    """Return a datagram carrying ``payload`` with no encryption at all."""
    return json.dumps(payload).encode()


UNREADABLE_REPLY: dict[str, Any] = {"t": "res", "mac": DEVICE_ID, "r": 400}


def status_reply(values: dict[str, Any]) -> dict[str, Any]:
    """Return the decrypted body of a pump's answer to a status request."""
    return {
        "t": "dat",
        "mac": DEVICE_ID,
        "r": 200,
        "cols": list(values),
        "dat": list(values.values()),
    }


def write_reply(params: dict[str, Any], status: int = 200) -> dict[str, Any]:
    """Return the decrypted body of a pump's answer to a write."""
    return {
        "t": "res",
        "mac": DEVICE_ID,
        "r": status,
        "opt": list(params),
        "p": list(params.values()),
        "val": list(params.values()),
    }


def bad_tag(datagram: bytes) -> bytes:
    """Swap a GCM reply's tag for one the device key didn't make."""
    envelope = json.loads(datagram)
    envelope["tag"] = _b64(bytes(16))
    return json.dumps(envelope).encode()


def garbled(datagram: bytes) -> bytes:
    """Swap a reply's encrypted payload for bytes that aren't one."""
    envelope = json.loads(datagram)
    envelope["pack"] = _b64(bytes(range(32)))
    return json.dumps(envelope).encode()


def not_base64(datagram: bytes) -> bytes:
    """Swap a reply's encrypted payload for text that isn't even base64."""
    envelope = json.loads(datagram)
    envelope["pack"] = "not base64!"
    return json.dumps(envelope).encode()


class WirePump:
    """Answers the client's requests like a pump at ``ip`` would.

    ``received`` logs every request sent to the pump, as its encryption and
    decrypted body, whether or not the pump could read it.

    Scenario knobs:
    - ``silent``: the pump never answers.
    - ``understands``: which request bodies the pump answers; it silently
      ignores the rest, like firmware that doesn't know a message format.
    - ``answers_empty``: which request bodies the pump answers with no values.
    - ``answers_unreadable``: the pump answers a request it can't decrypt with
      an error in its own encryption, rather than ignoring it.
    - ``write_status``: the ``r`` code the pump answers writes with.
    - ``ahead``: datagrams that reach the client ahead of every reply, as if
      someone else on the network raced the pump.
    - ``chatter``: a datagram that keeps arriving, forever, while the client waits.
    - ``tamper``: rewrites each reply datagram the pump sends.
    - ``ip``: where the pump is; change it to move the pump to a new address.
    - ``cid_in_scan_reply``: whether the pump names itself in the plaintext
      envelope of its answer to a scan.
    - ``neighbours``: other devices' answers to a broadcast scan, which reach
      the client ahead of the pump's own.
    ``scans`` counts the broadcast scans the pump heard.
    """

    def __init__(
        self,
        *,
        encryption: str = ECB,
        values: dict[str, Any] | None = None,
        ip: str = PUMP_IP,
    ) -> None:
        self.encryption = encryption
        self.values: dict[str, Any] = dict(values or {})
        self.ip = ip
        self.silent = False
        self.understands: Callable[[dict[str, Any]], bool] = lambda request: True
        self.answers_empty: Callable[[dict[str, Any]], bool] = lambda request: False
        self.answers_unreadable = False
        self.write_status = 200
        self.ahead: list[Datagram] = []
        self.chatter: Datagram | None = None
        self.tamper: Callable[[bytes], bytes] | None = None
        self.received: list[Request] = []
        self.cid_in_scan_reply = True
        self.neighbours: list[Datagram] = []
        self.scans = 0

    @property
    def address(self) -> Address:
        return (self.ip, PUMP_PORT)

    def socket(self) -> FakeSocket:
        return FakeSocket(self)

    def datagrams_after_send(self, data: bytes, address: Address) -> list[Datagram]:
        """Return what reaches the client after it sends ``data`` to ``address``."""
        datagrams = list(self.ahead)
        if address == BROADCAST and data == SCAN:
            self.scans += 1
            datagrams.extend(self.neighbours)
            if not self.silent:
                reply = scan_reply(cid_in_envelope=self.cid_in_scan_reply)
                datagrams.append((reply, self.address))
            return datagrams
        if address != self.address:
            return datagrams
        sniffed = _sniff(data)
        if sniffed is not None:
            self.received.append(sniffed)
        if self.silent:
            return datagrams
        # Like a real pump, it reads only its own encryption.
        encryption, request = sniffed if sniffed is not None else (None, None)
        if encryption != self.encryption:
            if self.answers_unreadable:
                datagrams.append((seal(UNREADABLE_REPLY, encryption=self.encryption), self.address))
        elif request is not None and self.understands(request):
            reply = seal(self._respond(request), encryption=self.encryption)
            if self.tamper is not None:
                reply = self.tamper(reply)
            datagrams.append((reply, self.address))
        return datagrams

    def _respond(self, request: dict[str, Any]) -> dict[str, Any]:
        if request.get("t") == "cmd":
            params = dict(zip(request["opt"], request["p"], strict=True))
            if self.write_status == 200:
                self.values.update(params)
            return write_reply(params, self.write_status)
        keys = request.get("cols") or request.get("opt") or []
        if self.answers_empty(request):
            keys = []
        return status_reply({key: self.values[key] for key in keys if key in self.values})


def _sniff(data: bytes) -> Request | None:
    """Decrypt a request with whichever encryption the client sealed it in."""
    try:
        envelope = json.loads(data)
        packed = base64.b64decode(envelope["pack"])
        if "tag" in envelope:
            raw = _gcm().decrypt_and_verify(packed, base64.b64decode(envelope["tag"]))
            return GCM, json.loads(raw)
        return ECB, json.loads(unpad(_ecb().decrypt(packed), AES.block_size))
    except (KeyError, TypeError, ValueError):
        return None


class FakeSocket:
    """The client's end of the network, wired to a fake pump."""

    def __init__(self, pump: WirePump) -> None:
        self._pump = pump
        self._inbox: asyncio.Queue[Datagram] = asyncio.Queue()

    async def sendto(self, data: bytes, address: Address) -> None:
        for datagram in self._pump.datagrams_after_send(data, address):
            self._inbox.put_nowait(datagram)

    async def recvfrom(self) -> Datagram:
        chatter = self._pump.chatter
        if chatter is None or not self._inbox.empty():
            return await self._inbox.get()
        await asyncio.sleep(0.005)
        return chatter

    def close(self) -> None:
        pass
