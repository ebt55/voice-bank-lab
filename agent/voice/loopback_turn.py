"""One allocation between an authenticated local browser and its local ICE socket."""

import asyncio
from contextlib import suppress
from secrets import token_hex
from struct import error as StructError, pack, unpack
from time import monotonic

from aioice import stun, turn


LOOPBACK = "127.0.0.1"
REALM = "voice-loopback"
UNCLAIMED_SECONDS = 20
MAX_CONTROL_REQUESTS = 128
MAX_PACKETS = 100_000
MAX_CLIENT_FRAMES = MAX_PACKETS + 512
MAX_PACKET_BYTES = 4096
MAX_WRITE_BUFFER = 128 * 1024


class _PeerDatagrams(asyncio.DatagramProtocol):
    def __init__(self, lease):
        self.lease = lease

    def datagram_received(self, payload, source):
        self.lease._from_peer(payload, source)


class LoopbackTurn:
    """Scoped TURN/TCP client leg with a single, loopback-only UDP peer leg.

    The offer owns this lease once, and only the server's own SDP may supply
    the UDP destination. No peer packets can pass before that port is pinned.
    """

    def __init__(self, origin, *, claimed_lifetime_seconds):
        self.id = token_hex(16)
        self.origin = origin
        self._username = token_hex(16)
        self._credential = token_hex(24)
        self._nonce = token_hex(24).encode("ascii")
        self._key = turn.make_integrity_key(self._username, REALM, self._credential)
        self._unclaimed_until = monotonic() + UNCLAIMED_SECONDS
        self._expires_at = self._unclaimed_until + claimed_lifetime_seconds
        self._listen = None
        self._udp = None
        self._writer = None
        self._task = None
        self._ever_allocated = False
        self._disconnected = asyncio.Event()
        self._peer = None
        self._permission = False
        self._channel = None
        self._control = self._frames = self._sent = self._received = 0
        self._claimed = False
        self._closed = False

    async def start(self):
        self._listen = await asyncio.start_server(self._serve, LOOPBACK, 0, limit=2 * MAX_PACKET_BYTES)

    @property
    def relay_port(self):
        return self._udp.get_extra_info("sockname")[1] if self._udp else None

    @property
    def expired(self):
        deadline = self._expires_at if self._claimed else self._unclaimed_until
        return self._closed or monotonic() >= deadline

    def issue(self):
        port = self._listen.sockets[0].getsockname()[1]
        return {"lease_id":self.id, "ice_server":{
            "urls":f"turn:{LOOPBACK}:{port}?transport=tcp", "username":self._username, "credential":self._credential,
        }}

    async def wait_unclaimed(self):
        with suppress(TimeoutError):
            async with asyncio.timeout(max(0, self._unclaimed_until - monotonic())):
                await self._disconnected.wait()

    def claim(self, lease_id, origin):
        if self.expired or self._claimed or self.relay_port is None or lease_id != self.id or origin != self.origin:
            return False
        self._claimed = True
        return True

    def pin_answer(self, sdp):
        addresses = {tuple(line.split()[4:6]) for line in sdp.splitlines() if line.startswith("a=candidate:")}
        (host, port), = addresses
        peer = (host, int(port))
        if (not self._claimed or self.expired or host != LOOPBACK or peer[1] == self.relay_port
                or not 0 < peer[1] < 65536 or self._peer is not None):
            raise ValueError("Expected a fresh local media endpoint for the active lease")
        self._peer = peer

    def matches_route(self, local, remote):
        return (not self.expired and self._permission and self.relay_port is not None
                and local == self._peer and remote == (LOOPBACK, self.relay_port))

    async def _serve(self, reader, writer):
        source = writer.get_extra_info("peername")
        if self.expired or self._writer is not None or not source or source[0] != LOOPBACK:
            writer.close()
            return
        self._writer = writer
        self._task = asyncio.current_task()
        try:
            async with asyncio.timeout(max(0, self._expires_at - monotonic())):
                while not self.expired and not writer.is_closing():
                    first = await reader.readexactly(4)
                    self._frames += 1
                    if self._frames > MAX_CLIENT_FRAMES:
                        return
                    kind, length = unpack("!HH", first)
                    if length > MAX_PACKET_BYTES:
                        return
                    if 0x4000 <= kind <= 0x4FFF:
                        payload = await reader.readexactly(length + stun.padding_length(length))
                        if self._channel == kind:
                            self._to_peer(payload[:length])
                        continue
                    if kind & 0xC000 or length % 4:
                        return
                    data = first + await reader.readexactly(16 + length)
                    if data[4:8] != pack("!I", stun.COOKIE):
                        return
                    try:
                        request = stun.parse_message(data)
                    except (ValueError, StructError):
                        return
                    await self._request(request, source)
        except (TimeoutError, OSError, asyncio.IncompleteReadError):
            pass
        finally:
            self._drop_udp()
            self._disconnected.set()
            writer.close()
            with suppress(OSError):
                await writer.wait_closed()

    async def _request(self, request, source):
        attrs, method = request.attributes, request.message_method
        destination = attrs.get("XOR-PEER-ADDRESS")
        if method == stun.Method.SEND and request.message_class == stun.Class.INDICATION:
            if destination == self._peer:
                self._to_peer(attrs.get("DATA"))
            return
        self._control += 1
        if self._control > MAX_CONTROL_REQUESTS:
            self._writer.close()
            return
        if request.message_class != stun.Class.REQUEST:
            return
        authenticated = (attrs.get("USERNAME") == self._username and attrs.get("REALM") == REALM
                         and attrs.get("NONCE") == self._nonce and request.check_message_integrity(self._key))
        if not authenticated:
            self._reply(request, {"ERROR-CODE":(401,"Unauthorized"),"REALM":REALM,"NONCE":self._nonce}, error=True)
            return
        lifetime = max(1, int(self._expires_at - monotonic()))
        channel = attrs.get("CHANNEL-NUMBER", 0)
        if method == stun.Method.ALLOCATE and not self._ever_allocated and attrs.get("REQUESTED-TRANSPORT") == turn.UDP_TRANSPORT:
            self._ever_allocated = True
            loop = asyncio.get_running_loop()
            self._udp, _ = await loop.create_datagram_endpoint(lambda:_PeerDatagrams(self), local_addr=(LOOPBACK, 0))
            self._reply(request, {"XOR-RELAYED-ADDRESS":(LOOPBACK,self.relay_port),"XOR-MAPPED-ADDRESS":source,"LIFETIME":lifetime}, auth=True)
        elif self._udp and method == stun.Method.CREATE_PERMISSION and destination == self._peer and destination is not None:
            self._permission = True
            self._reply(request, {}, auth=True)
        elif (self._udp and method == stun.Method.CHANNEL_BIND and destination == self._peer and destination is not None
              and 0x4000 <= channel <= 0x4FFF and self._channel in (None, channel)):
            self._permission = True
            self._channel = channel
            self._reply(request, {}, auth=True)
        elif self._udp and method == stun.Method.REFRESH:
            lifetime = 0 if attrs.get("LIFETIME") == 0 else lifetime
            self._reply(request, {"LIFETIME":lifetime}, auth=True)
            if not lifetime:
                self._drop_udp()
        else:
            self._reply(request, {"ERROR-CODE":(403,"Forbidden")}, error=True, auth=True)

    def _reply(self, request, attributes, *, error=False, auth=False):
        response = stun.Message(request.message_method, stun.Class.ERROR if error else stun.Class.RESPONSE,
                                request.transaction_id, attributes)
        if auth:
            response.add_message_integrity(self._key)
        else:
            response.add_fingerprint()
        self._write(bytes(response))

    def _write(self, data):
        if self._writer is None or self._writer.is_closing():
            return
        if self._writer.transport.get_write_buffer_size() > MAX_WRITE_BUFFER:
            self._writer.close()
            return
        self._writer.write(data)

    def _to_peer(self, payload):
        if (self.expired or not self._permission or self._udp is None or self._peer is None or self._sent >= MAX_PACKETS
                or not isinstance(payload, bytes) or not 0 < len(payload) <= MAX_PACKET_BYTES):
            return
        self._udp.sendto(payload, self._peer)
        self._sent += 1

    def _from_peer(self, payload, source):
        if (self.expired or not self._permission or source != self._peer or self._received >= MAX_PACKETS
                or not 0 < len(payload) <= MAX_PACKET_BYTES):
            return
        if self._channel is not None:
            data = pack("!HH", self._channel, len(payload)) + payload + bytes(stun.padding_length(len(payload)))
        else:
            data = bytes(stun.Message(stun.Method.DATA, stun.Class.INDICATION,
                                     attributes={"XOR-PEER-ADDRESS":source,"DATA":payload}))
        self._write(data)
        self._received += 1

    def _drop_udp(self):
        self._permission = False
        self._channel = None
        if self._udp is not None:
            self._udp.close()
            self._udp = None

    async def close(self):
        self._closed = True
        self._drop_udp()
        if self._listen is not None:
            self._listen.close()
        if self._writer is not None:
            self._writer.transport.abort()
        if self._task is not None:
            await asyncio.gather(self._task, return_exceptions=True)
        if self._listen is not None:
            await self._listen.wait_closed()
