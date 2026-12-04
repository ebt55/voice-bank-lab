"""Evidence specific to the one C018 qualification after an incomplete committed receipt."""

from hashlib import sha256
import json
from pathlib import Path

from tools.duplex_evidence_review import authorized_delta


PLAN = "8297b5b8764f659836f826dd4e15ec98bc3e9a9a3d5192685efc08562e9af1b9"
RESULT = "13d6425113e61e88410d3fca8fb4148791432bce3f77ed410633805b121aa1e2"
REPLAY_SOURCES = ("agent/voice/server.py", "agent/voice/webrtc_media.py", "web/app/call/session.ts",
                  "web/app/call/playout.ts", "web/public/playout-observer.js")
# Locked to the successful independent native control artifact before this assignment can be used.
CONTROL_FILE = "docs/evidence/receipt-render-recovery/summary.json"
CONTROL_SHA256 = "e2484d455f61397ee51e28c817f8e4d703b0742699f0274a82f0ca7201dd8812"


def require(ok, message):
    if not ok:
        raise ValueError(message)


def rows(events, kind, **fields):
    return [r for r in events if r.get("kind", r.get("type")) == kind and all(r.get(k) == v for k,v in fields.items())]


def one(events, kind, **fields):
    found = rows(events, kind, **fields)
    return found[0] if len(found) == 1 else {}


def predecessor(out, expected_batch):
    read = lambda name: json.loads((out / name).read_bytes())
    prior = read("admission.json")
    stated = prior.pop("plan_sha256")
    require(prior.get("batch") == expected_batch and stated == PLAN == sha256(json.dumps(
        prior, sort_keys=True, separators=(",", ":")).encode()).hexdigest(), "Unexpected post-source assignment")
    require(sha256((out / "result.json").read_bytes()).hexdigest() == RESULT, "Unexpected post-source result")
    result = read("result.json")
    require(result["passed"] is False and result["writes"] == 1 and result["sent_fresh_yes"] and all(
        sha256((out / name).read_bytes()).hexdigest() == result["sha256"][name]
        for name in ("trace.jsonl", "browser.json", "speech.json", "uplink.flac", "audio.flac")), "Post-source recording changed")
    trace = [json.loads(line) for line in (out / "trace.jsonl").read_bytes().splitlines() if line.strip()]
    bank = one(trace, "bank_audit").get("events", [])
    callers = rows(bank, "caller")
    require([(r.get("input_turn_id"),r.get("source_occurrence"),r.get("trusted")) for r in callers] == [(1,1,True),(2,2,True)]
            and callers[1].get("intent") == "affirmative", "Post-source caller identities or affirmative differ")
    for caller in callers:
        final = one(trace, "caller_transcript", final=True, input_turn_id=caller["input_turn_id"],
                    source_occurrence=caller["source_occurrence"], text=caller["text"])
        require(final, "Post-source provider final does not match the bound caller")
    delta = one(bank, "state_delta")
    pid = delta.get("proposal_id")
    require(pid and delta.get("affirmative_seq") == callers[1]["seq"] and delta.get("action") == "convert_to_emi" and
            delta.get("args") == {"transaction_id":"TX-C018-1", "term_months":12} and
            delta.get("changes") == one(trace, "exploratory_db_diff").get("changes") == authorized_delta(),
            "Post-source original lacks its sole authorized C018 transaction")
    receipt = one(bank, "tool_result", name="commit_action", call_seq=delta["call_seq"], ok=True).get("result", {}).get("receipt", {})
    turn = one(trace, "agent_text", input_turn_id=2, text=receipt.get("spoken_text")).get("turn_id")
    receiver = read("browser.json")["events"]
    require(receipt.get("proposal_id") == pid and type(turn) is int and
            one(trace, "playout_ack_rejected", turn_id=turn, matching_proof=True, has_reference=True) and
            not rows(trace, "playout_ack", turn_id=turn) and not rows(receiver, "assistant_played", turn_id=turn) and
            one(bank, "played", receipt_proposal_id=pid, completed=False, receipt_complete=False),
            "The committed predecessor receipt must have an unaccepted receiver proof")
    ticket = read("ticket.json")
    require(ticket["batch"] == expected_batch and one(trace, "budget_reserved", ticket=ticket["ticket"]), "Wrong predecessor ticket")
    return {"batch": expected_batch, "plan_sha256": PLAN, "result_sha256": RESULT, "ticket": ticket["ticket"],
            "proposal_id": pid, "trusted_source_occurrences": [1,2], "committed_writes": 1, "accepted_receipt_acks": 0}


def control_evidence(root, sources):
    artifact = Path(root) / CONTROL_FILE
    require(CONTROL_SHA256 and artifact.is_file() and sha256(artifact.read_bytes()).hexdigest() == CONTROL_SHA256,
            "The fixed native receipt replay controls are not yet verified")
    control = json.loads(artifact.read_bytes())
    source_result = Path(root) / "docs/evidence/live-speech-receipt-after/result.json"
    require(source_result.is_file() and sha256(source_result.read_bytes()).hexdigest() == RESULT, "The replay control source recording changed")
    original = json.loads(source_result.read_bytes())["sha256"]
    require((control.get("original_trace_sha256"),control.get("original_audio_sha256")) == (original["trace.jsonl"],original["audio.flac"]),
            "The native controls do not reference the observed incomplete receipt")
    expected = {p:sources[p] for p in REPLAY_SOURCES}
    raw = control.get("source_sha256", {})
    git_lf = control.get("source_lf_sha256", {})
    require(set(raw) == set(git_lf) == set(expected) and all(expected[p] in (raw[p],git_lf[p]) for p in expected),
            "The installed receipt replay does not match its native qualification evidence")
    outcomes = {"healthy":(0,1), "recover":(1,1), "double":(1,0), "barge":(1,0), "hangup":(1,0)}
    cases = control.get("calls", [])
    require(len(cases) == 2 * len(outcomes) and {(r.get("browser"), r.get("mode")) for r in cases} ==
            {(browser, mode) for browser in ("chrome","msedge") for mode in outcomes}, "Missing required native replay controls")
    builds = set()
    for row in cases:
        folder = artifact.parent / row["browser"] / row["mode"]
        require(row.get("passed") is True and row.get("writes") == 1 and row.get("provider_requests") == 0 and
                (row.get("replays"), row.get("receipt_deliveries")) == outcomes[row["mode"]] and all(
                    (folder / p).is_file() and sha256((folder / p).read_bytes()).hexdigest() == row.get("evidence_sha256", {}).get(p)
                    for p in ("control.json", "trace.jsonl", "browser.json", "audio.flac")), "Native replay measurement or raw evidence differs")
        source = json.loads((folder / "control.json").read_bytes())
        require(source.get("source_unchanged") is True and source.get("source_sha256") == raw and source.get("next_build"),
                "Native controls do not share the same implementation")
        builds.add(source["next_build"])
    chunks = control.get("compiled_call_chunks", {})
    require(len(builds) == 1 and control.get("next_build") in builds and chunks and all(
        isinstance(p, str) and p.startswith("page-") and p.endswith(".js") and Path(p).name == p and isinstance(h, str) and len(h) == 64
        for p,h in chunks.items()), "Native controls used different or unidentified compiled receipt clients")
    return {"path": CONTROL_FILE, "sha256": CONTROL_SHA256, "source_sha256": expected, "native_source_sha256": raw,
            "source_lf_sha256":git_lf, "next_build": control["next_build"],
            "compiled_call_chunks":chunks, "native_cases":len(cases)}


def rtp_observation(browser):
    both = {("inbound-rtp","audio/opus"), ("outbound-rtp","audio/opus")}
    def traffic(streams):
        return {(r.get("type"), str(r.get("codec")).lower()) for r in streams
                if all(type(r.get(k)) is int and r[k] > 0 for k in ("packets","bytes"))}
    terminal = traffic(browser.get("rtp", []))
    result = {"final_rtp_snapshot": "verified" if both <= terminal else "partial" if terminal else "empty", "rtp_proof_source": None}
    if both <= terminal:
        return {**result, "rtp_proof_source": "terminal_snapshot"}
    for index, sample in enumerate(browser.get("rtp_samples", [])):
        if (sample.get("peer_state") == "connected" and not sample.get("outcome") and type(sample.get("frame")) is int and
                browser["first_frame"] <= sample["frame"] <= browser["end_frame"] and both <= traffic(sample.get("streams", []))):
            return {**result, "rtp_proof_source": "connected_observation", "rtp_sample_index": index, "rtp_sample_frame": sample["frame"]}
    return result


def receipt_delivery(out, trace, bank, browser, delivered, receipt):
    """Identify the accepted media attempt and its source without treating a write or queued PCM as playout."""
    turn, pid = delivered["turn_id"], receipt["proposal_id"]
    ack = one(trace, "playout_ack", turn_id=turn)
    heard = one(browser["events"], "assistant_played", turn_id=turn)
    require(ack and heard, "Final receipt needs one accepted native and server observation")
    offered = rows(trace, "receipt_replay_start")
    if not offered:
        require(not delivered.get("render_attempt_id") and not ack.get("render_attempt_id") and not heard.get("render_attempt_id"),
                "Receipt attempt is unbound")
        return {"receipt_delivery_path": "original", "receipt_delivery_attempt": 1}
    start = one(trace, "receipt_replay_start", turn_id=turn, proposal_id=pid)
    token = start.get("render_attempt_id")
    require(len(offered) == 1 and isinstance(token, str) and token, "Expected exactly one bounded redelivery")
    media = one(trace, "receipt_replay_media_start", turn_id=turn, proposal_id=pid, render_attempt_id=token)
    cached = one(trace, "receipt_audio_cached", turn_id=turn, proposal_id=pid)
    reference = one(trace, "assistant_render_reference", turn_id=turn, delivery_attempt=2, render_attempt_id=token)
    tts = one(trace, "tts_stream", turn_id=turn)
    require(media and cached and reference and tts and len(cached.get("pcm_sha256", "")) == 64 and
            cached["pcm_sha256"] == media.get("pcm_sha256") and media.get("samples") == cached.get("samples") == tts.get("samples") and
            media.get("sample_rate") == tts.get("sample_rate") and media["samples"] > 0,
            "A fresh receipt observation must use the exact already submitted receipt PCM")
    prior = [r for r in rows(trace, "assistant_render_reference", turn_id=turn) if not r.get("render_attempt_id")]
    require(reference.get("proposal_id") == pid and len(reference.get("proof_sha256", "")) == 64 and
            all(r.get("proof_sha256") != reference["proof_sha256"] for r in prior), "Redelivery reused a receiver challenge")
    wire = browser["events"]
    arm = one(wire, "receipt_replay_start", turn_id=turn, proposal_id=pid, render_attempt_id=token)
    challenge = one(wire, "playout_challenge", turn_id=turn, delivery_attempt=2, render_attempt_id=token)
    require(all(e.get("render_attempt_id") == token and e.get("delivery_attempt") == 2 for e in (ack, delivered, heard)) and
            cached["t_ms"] < start["t_ms"] <= media["t_ms"] < reference["t_ms"] <= ack["t_ms"] <= delivered["t_ms"] and
            arm and challenge and browser["first_frame"] <= arm["frame"] < challenge["frame"] <= heard["frame"] <= browser["end_frame"],
            "Receipt delivery is not linked to the replay's own fresh receiver proof")
    require(len(rows(bank, "state_delta")) == len(rows(bank, "tool_call", name="commit_action")) == 1 and
            not any(e["kind"] in ("llm_done", "tts_stream", "tts_first_audio", "caller_transcript") and e["t_ms"] >= start["t_ms"] for e in trace),
            "A media redelivery must not create another caller, model turn, speech synthesis or transaction")
    import soundfile as sf
    from tools.duplex_pilot_report import acoustic_bounds
    stereo, rate = sf.read(out / "audio.flac", start=arm["frame"] - browser["first_frame"], stop=heard["frame"] - browser["first_frame"], always_2d=True)
    active = acoustic_bounds(stereo[:, 1], rate) if stereo.shape[1] == 2 and rate == browser["sample_rate"] else None
    require(active and active[1] > active[0], "The independent right channel has no recorded replay speech")
    return {"receipt_delivery_path": "cached_redelivery", "receipt_delivery_attempt": 2, "render_attempt_id": token,
            "receipt_pcm_sha256": cached["pcm_sha256"], "receipt_replay_audible_frames": [arm["frame"] + n for n in active]}
