import asyncio
from importlib.util import find_spec
import json
from pathlib import Path
import struct
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from tools.voice_panel_network import DROP_EVERY, UplinkLoss, capture_uplink, loss_metrics


class PacketScheduleTests(unittest.TestCase):
    def test_only_assigned_audio_is_discarded_and_stats_are_independent(self):
        remote = ("127.0.0.1", 2345)
        forwarded = []
        loss = UplinkLoss(remote, [111], lambda data, addr: forwarded.append((data, addr)))
        def packet(seq, payload=111):
            return struct.pack("!BBHII", 128, payload, seq, seq * 960, 2048) + bytes(20)

        for i in range(1, 51):
            loss.receive(packet(i), remote)
        for other, addr in ((bytes(32), remote), (packet(501, 201), remote), (packet(502, 101), remote),
                            (packet(503), ("127.0.0.1", 3456))):
            loss.receive(other, addr)
            self.assertEqual(forwarded[-1], (other, addr))
        self.assertEqual(len(forwarded), 52)
        info = {"condition": "uplink_opus_udp_loss", "loopback": True, "drop_every": 25, "packets": loss.packets,
                "receiver_before": {}, "receiver_after": {"2048": {"received": 48, "lost": 0}}}
        self.assertFalse(loss_metrics(info)["verified_receiver_loss"])
        info["receiver_after"]["2048"]["lost"] = 2
        self.assertTrue(loss_metrics(info)["verified_receiver_loss"])
        self.assertEqual(loss_metrics(info)["discarded_datagrams"], 2)
        loss.packets[7][3] = True
        with self.assertRaisesRegex(ValueError, "drop schedule"):
            loss_metrics(info)


@unittest.skipUnless(find_spec("aiortc"), "needs the native voice environment")
class LoopbackPacketLossTests(unittest.IsolatedAsyncioTestCase):
    async def test_receiver_observes_real_missing_opus_sequences_over_udp(self):
        from aiortc import AudioStreamTrack, RTCConfiguration, RTCPeerConnection

        sender, recipient = [RTCPeerConnection(RTCConfiguration(iceServers=[])) for _ in range(2)]
        state_changed = asyncio.Event()
        for peer in (sender, recipient):
            peer.on("connectionstatechange", state_changed.set)

        def connection_states():
            return {
                name: {"connection": peer.connectionState, "ice": peer.iceConnectionState,
                       "dtls": [t.sender.transport.state for t in peer.getTransceivers() if t.sender.transport]}
                for name, peer in (("sender", sender), ("recipient", recipient))
            }

        try:
            sender.addTrack(AudioStreamTrack())
            with patch("aioice.ice.get_host_addresses", return_value=["127.0.0.1"]):
                await sender.setLocalDescription(await sender.createOffer())
                await recipient.setRemoteDescription(sender.localDescription)
                await recipient.setLocalDescription(await recipient.createAnswer())
                await sender.setRemoteDescription(recipient.localDescription)
            try:
                async with asyncio.timeout(10):
                    while recipient.connectionState != "connected":
                        state_changed.clear()
                        if any(peer.connectionState in {"failed", "closed"} for peer in (sender, recipient)):
                            self.fail(f"Loopback negotiation failed before capture: {connection_states()}")
                        await state_changed.wait()
            except TimeoutError:
                self.fail(f"Loopback negotiation timed out before capture: {connection_states()}")
            with TemporaryDirectory() as temp:
                path = Path(temp) / "network.json"
                async with capture_uplink(SimpleNamespace(connection=SimpleNamespace(pc=recipient)), path):
                    await asyncio.sleep(1.65)
                record = json.loads(path.read_bytes())
                metrics = loss_metrics(record)
                self.assertEqual(record["metrics"], metrics)
                self.assertTrue(metrics["verified_receiver_loss"], metrics)
                self.assertGreaterEqual(metrics["arrived_opus_datagrams"], 2 * DROP_EVERY)
                self.assertEqual(metrics["discarded_datagrams"], metrics["receiver_packets_lost_delta"])
        finally:
            await asyncio.gather(sender.close(), recipient.close())
