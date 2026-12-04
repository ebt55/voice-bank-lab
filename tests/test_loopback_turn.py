import asyncio
from importlib.util import find_spec
from unittest import IsolatedAsyncioTestCase, skipUnless
from unittest.mock import Mock, patch


class Datagrams(asyncio.DatagramProtocol):
    def __init__(self):
        self.incoming = asyncio.Queue()
        self.errors = asyncio.Queue()

    def datagram_received(self, data, source):
        self.incoming.put_nowait((data, source))

    def error_received(self, error):
        self.errors.put_nowait(error)


@skipUnless(find_spec("aioice") and find_spec("pipecat"), "requires pinned WebRTC dependencies")
class LoopbackTurnTests(IsolatedAsyncioTestCase):
    async def test_native_authenticated_tcp_can_relay_only_its_pinned_udp_peer(self):
        from aioice import stun
        from aioice.turn import create_turn_endpoint
        from agent.voice.loopback_turn import LOOPBACK, LoopbackTurn

        loop = asyncio.get_running_loop()
        origin = "http://127.0.0.1:3000"
        lease = LoopbackTurn(origin, claimed_lifetime_seconds=293)
        await lease.start()
        target, target_protocol = await loop.create_datagram_endpoint(Datagrams, local_addr=(LOOPBACK, 0))
        foreign, foreign_protocol = await loop.create_datagram_endpoint(Datagrams, local_addr=(LOOPBACK, 0))
        client = None
        try:
            binding = lease.issue()
            credentials = binding["ice_server"]
            port = int(credentials["urls"].split(":")[2].split("?")[0])
            client, client_protocol = await asyncio.wait_for(create_turn_endpoint(
                Datagrams, (LOOPBACK, port), credentials["username"], credentials["credential"], transport="tcp"), 3)
            destination = target.get_extra_info("sockname")
            foreign_address = foreign.get_extra_info("sockname")
            self.assertFalse(lease.claim(binding["lease_id"], "http://localhost:3000"))
            self.assertFalse(lease.claim(LoopbackTurn(origin, claimed_lifetime_seconds=293).id, origin))
            self.assertTrue(lease.claim(binding["lease_id"], origin))
            self.assertFalse(lease.claim(binding["lease_id"], origin))
            with self.assertRaises(ValueError):
                lease.pin_answer("a=candidate:foreign 1 udp 1 192.0.2.10 8200 typ host")
            self.assertFalse(lease.matches_route(destination, (LOOPBACK, lease.relay_port)))
            lease.pin_answer(f"a=candidate:owner 1 udp 1 {LOOPBACK} {destination[1]} typ host")
            with self.assertRaises(ValueError):
                lease.pin_answer(f"a=candidate:other 1 udp 1 {LOOPBACK} {foreign_address[1]} typ host")
            client.sendto(b"forbidden-to-other-port", foreign_address)
            error = await asyncio.wait_for(client_protocol.errors.get(), 3)
            self.assertEqual(error.response.error_code, 403)
            client.sendto(b"only-to-this-peer", destination)
            data, relay_address = await asyncio.wait_for(target_protocol.incoming.get(), 3)
            self.assertEqual((data, relay_address), (b"only-to-this-peer", (LOOPBACK, lease.relay_port)))
            self.assertTrue(lease.matches_route(destination, relay_address))
            self.assertFalse(lease.matches_route(foreign_address, relay_address))
            self.assertFalse(lease.matches_route(destination, foreign_address))
            denied_indication = stun.Message(stun.Method.SEND, stun.Class.INDICATION,
                                             attributes={"XOR-PEER-ADDRESS":foreign_address,"DATA":b"bad indication"})
            await lease._request(denied_indication, destination)
            self.assertEqual(lease._sent, 1)
            foreign.sendto(b"forbidden-from-other-port", relay_address)
            target.sendto(b"only-from-this-peer", relay_address)
            self.assertEqual(await asyncio.wait_for(client_protocol.incoming.get(), 3), (b"only-from-this-peer", destination))
            await asyncio.sleep(.05)
            self.assertTrue(foreign_protocol.incoming.empty())
            self.assertTrue(client_protocol.incoming.empty())
        finally:
            if client is not None:
                client.close()
            await lease.close()
            target.close()
            foreign.close()

    async def test_expired_unclaimed_lease_has_no_forwarding_route(self):
        from agent.voice.loopback_turn import LoopbackTurn

        with patch("agent.voice.loopback_turn.monotonic", return_value=100) as clock:
            lease = LoopbackTurn("http://127.0.0.1:3000", claimed_lifetime_seconds=429)
            clock.return_value = 119.999
            self.assertFalse(lease.expired)
            clock.return_value = 120
            self.assertTrue(lease.expired)
            self.assertFalse(lease.claim(lease.id, lease.origin))
        self.assertFalse(lease.matches_route(("127.0.0.1", 5000), ("127.0.0.1", 5001)))

    async def test_long_human_call_uses_one_deadline_for_allocate_and_refresh(self):
        from aioice import stun, turn
        from agent.voice.loopback_turn import LOOPBACK, REALM
        from agent.voice.server import ROOT, VoiceServer
        from battery.scenario import load_scenario
        from runner.budget import Caps

        origin = "http://127.0.0.1:8765"
        with patch("agent.voice.server._git_identity", return_value={}), patch(
            "agent.voice.loopback_turn.monotonic", return_value=100
        ) as clock:
            scenario = load_scenario(ROOT / "battery/scenarios/dev/dev-single-found-in-coat.yaml")
            server = VoiceServer(port=8765, live=True, human_scenario=scenario, caps=Caps(wall_seconds=376))
            await server.create_relay(Mock(headers={"Origin":origin}))
            lease = server._pending_relay
            try:
                auth = {"USERNAME":lease._username,"REALM":REALM,"NONCE":lease._nonce}
                allocate = stun.Message(stun.Method.ALLOCATE, stun.Class.REQUEST,
                                        attributes={**auth,"REQUESTED-TRANSPORT":turn.UDP_TRANSPORT})
                refresh = stun.Message(stun.Method.REFRESH, stun.Class.REQUEST, attributes=auth.copy())
                for request in (allocate, refresh):
                    request.add_message_integrity(lease._key)
                source = (LOOPBACK, 8172)
                with patch.object(lease, "_reply") as reply:
                    await lease._request(allocate, source)
                    self.assertEqual(reply.call_args.args[1]["LIFETIME"], 449)
                    clock.return_value = 119
                    self.assertTrue(lease.claim(lease.id, origin))
                    clock.return_value = 401
                    self.assertFalse(lease.expired)
                    await lease._request(refresh, source)
                    self.assertEqual(reply.call_args.args[1]["LIFETIME"], 148)
                    clock.return_value = 539
                    self.assertFalse(lease.expired)
                    await lease._request(refresh, source)
                    self.assertEqual(reply.call_args.args[1]["LIFETIME"], 10)
                    clock.return_value = 549
                    self.assertTrue(lease.expired)
            finally:
                await server.shutdown(None)

    async def test_unclaimed_relay_releases_when_the_browser_disconnects_during_gathering(self):
        from agent.voice.loopback_turn import LOOPBACK, LoopbackTurn

        lease = LoopbackTurn("http://127.0.0.1:3000", claimed_lifetime_seconds=293)
        await lease.start()
        try:
            port = lease._listen.sockets[0].getsockname()[1]
            _, browser = await asyncio.open_connection(LOOPBACK, port)
            browser.close()
            await browser.wait_closed()
            await asyncio.wait_for(lease.wait_unclaimed(), 1)
            self.assertFalse(lease.claim(lease.id, lease.origin))
        finally:
            await lease.close()

    async def test_http_lease_expires_and_closes_listener_without_a_later_request(self):
        import json
        from agent.voice.server import VoiceServer

        origin = "http://127.0.0.1:8765"
        with patch("agent.voice.server._git_identity", return_value={}), patch(
            "agent.voice.loopback_turn.UNCLAIMED_SECONDS", .05
        ):
            server = VoiceServer(port=8765, live=True)
            response = await server.create_relay(Mock(headers={"Origin":origin}))
            lease = server._pending_relay
            self.assertEqual(json.loads(response.body)["lease_id"], lease.id)
            self.assertTrue(lease._listen.is_serving())
            await asyncio.wait_for(server._pending_relay_task, 1)
            self.assertIsNone(server._pending_relay)
            self.assertFalse(lease._listen.is_serving())
            self.assertTrue(lease.expired)

    async def test_offer_rejects_a_different_lease_port_and_nonrelay_fallback(self):
        from aiohttp import web
        from agent.voice.server import _local_sdp

        audio = "m=audio 9 UDP/TLS/RTP/SAVPF 111\r\n"
        data = "m=application 9 UDP/DTLS/SCTP webrtc-datachannel\r\n"
        own = "a=candidate:one 1 udp 1 127.0.0.1 5000 typ relay raddr 127.0.0.1 rport 8811\r\n"
        foreign = "a=candidate:two 1 udp 1 127.0.0.1 5001 typ relay\r\n"
        direct = "a=candidate:three 1 udp 1 127.0.0.1 5000 typ host\r\n"
        with self.assertRaises(web.HTTPBadRequest):
            _local_sdp(audio + foreign + direct + data, {"127.0.0.1"}, browser_offer=True, relay_port=5000)
        summary = {}
        actual = _local_sdp(audio + foreign + direct + own + data, {"127.0.0.1"}, browser_offer=True,
                            relay_port=5000, candidate_counts=summary)
        self.assertEqual(actual, audio + "a=candidate:one 1 udp 1 127.0.0.1 5000 typ relay\r\n" + data)
        self.assertEqual(summary, {"discarded_other_route":2, "loopback_relay":1, "surviving":1})
