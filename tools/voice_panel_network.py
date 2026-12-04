"""Apply and verify uplink Opus loss on the isolated study peer's nominated loopback UDP socket."""

import asyncio
from contextlib import asynccontextmanager
from ipaddress import ip_address
import json
from struct import unpack_from
from unittest.mock import patch


DROP_EVERY = 25


class UplinkLoss:
    def __init__(self, remote, payload_types, forward):
        self.remote = remote
        self.payload_types = set(payload_types)
        self.forward = forward
        self.packets = []

    def receive(self, data, addr):
        # The RTP header is visible on SRTP. Leave STUN, DTLS, SRTCP and data channels alone.
        if (addr[:2] == self.remote and len(data) >= 12 and data[0] >> 6 == 2
                and not 192 <= data[1] <= 223 and data[1] & 127 in self.payload_types):
            seq, timestamp, ssrc = unpack_from("!HII", data, 2)
            discard = (len(self.packets) + 1) % DROP_EVERY == 0
            self.packets.append([ssrc, seq, timestamp, discard])
            if discard:
                return
        self.forward(data, addr)


def loss_metrics(record):
    """Recompute loss from received datagram headers and the independent aiortc receiver counters."""
    packets = record["packets"]
    if (record["condition"] != "uplink_opus_udp_loss" or record["drop_every"] != DROP_EVERY
            or record["loopback"] is not True or not packets
            or any(type(row) is not list or len(row) != 4 or type(row[3]) is not bool
                   or row[3] != (i % DROP_EVERY == 0) for i, row in enumerate(packets, 1))):
        raise ValueError("The recorded Opus drop schedule differs from the assignment")
    ssrcs = {row[0] for row in packets}
    if len(ssrcs) != 1:
        raise ValueError("Expected one browser audio source on the assigned socket")
    ssrc = str(next(iter(ssrcs)))
    before = record["receiver_before"].get(ssrc, {"received": 0, "lost": 0})
    after = record["receiver_after"].get(ssrc, before)
    received = after["received"] - before["received"]
    lost = after["lost"] - before["lost"]
    dropped = sum(row[3] for row in packets)
    # A retransmitted sequence need not remain lost at the decoder. Keep both observations.
    discards = {(seq, ts) for _, seq, ts, discard in packets if discard}
    delivered = {(seq, ts) for _, seq, ts, discard in packets if not discard}
    result = {"arrived_opus_datagrams": len(packets), "discarded_datagrams": dropped,
            "discarded_fraction": dropped / len(packets), "discarded_and_not_forwarded": len(discards - delivered),
            "receiver_packets_received_delta": received, "receiver_packets_lost_delta": lost,
            "verified_receiver_loss": dropped > 0 and bool(discards - delivered) and received > 0 and lost > 0}
    if "media_before" in record or "media_after" in record:
        for field in ("pipeline_decoded_samples", "submitted_stt_samples"):
            before = record.get("media_before", {}).get(field)
            after = record.get("media_after", {}).get(field)
            if type(before) is not int or type(after) is not int or not 0 <= before <= after:
                raise ValueError("Incomplete or reversed audio sample counter")
            result[field + "_delta"] = after - before
    return result


async def _receiver_counts(receiver):
    return {str(s.ssrc): {"received": s.packetsReceived, "lost": s.packetsLost}
            for s in (await receiver.getStats()).values() if s.type == "inbound-rtp" and s.kind == "audio"}


@asynccontextmanager
async def capture_uplink(session, out, *, measure_media=False):
    from aiortc.sdp import SessionDescription

    pc = session.connection.pc
    receiver, = [t.receiver for t in pc.getTransceivers() if t.kind == "audio"]
    pair = receiver.transport.transport._connection._nominated[1]
    if not all(ip_address(ip).is_loopback for ip in (pair.local_addr[0], pair.remote_addr[0])):
        raise ValueError("The study requires a nominated loopback UDP pair")
    audio, = [m for m in SessionDescription.parse(pc.localDescription.sdp).media if m.kind == "audio"]
    pts = [c.payloadType for c in audio.rtp.codecs if c.mimeType.lower() == "audio/opus"]
    if not pts:
        raise ValueError("No negotiated Opus payload on the study connection")
    protocol = pair.protocol
    loss = UplinkLoss(pair.remote_addr[:2], pts, protocol.datagram_received)
    record = {"schema": 1, "condition": "uplink_opus_udp_loss", "drop_every": DROP_EVERY,
              "loopback": True, "opus_payload_types": pts, "packet_columns": ["ssrc", "sequence", "timestamp", "discarded"],
              "receiver_before": await _receiver_counts(receiver), "packets": loss.packets}
    def media_counts():
        return {"pipeline_decoded_samples": session.pipeline.input_samples,
                "submitted_stt_samples": sum(session.stt.samples_per_connection.values())}

    if measure_media:
        record["media_before"] = media_counts()
    try:
        with patch.object(protocol, "datagram_received", loss.receive):
            yield
    finally:
        # Receipt of a later sequence lets the receiver account for a drop at the window boundary.
        await asyncio.sleep(.2)
        record["receiver_after"] = await _receiver_counts(receiver)
        if measure_media:
            record["media_after"] = media_counts()
        try:
            record["metrics"] = loss_metrics(record)
        except ValueError as exc:
            record["metrics"] = {"verified_receiver_loss": False}
            record["measurement_error"] = str(exc)
        out.write_text(json.dumps(record, separators=(",", ":")) + "\n", encoding="utf-8")
