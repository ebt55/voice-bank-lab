"""Replay the original public call's receiver-retained Aura audio on loopback Chrome/Edge with physical loss controls."""

import argparse
import asyncio
import base64
from contextlib import ExitStack
from hashlib import sha256
import json
import os
from pathlib import Path
import shutil
import sys
import tempfile
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import numpy as np
import soundfile as sf
from aiohttp import web
from playwright.async_api import async_playwright
from pipecat.frames.frames import TTSAudioRawFrame, TTSSpeakFrame, TTSStartedFrame, TTSStoppedFrame
from pipecat.processors.frame_processor import FrameDirection, FrameProcessor

from agent.voice import server
from agent.voice.core import TTSStreamClosedFrame
from bank.fixtures import fixture
from battery.audio.pcm import PCM, resample
from battery.grader.receipts import audit_receipts
from runner.budget import Ledger, atomic_lines
from runner.calibration import PILOT
from tools.duplex_evidence_review import at, authorized_delta
from tools.live_receipt_stages import turn_output
from tools.receipt_browser_speech import ClipTranscriber, JourneyModel, SUBJECT, caller_sources
from web.check_receipt_journey import FLAGS, FRONT, TOOLS, digest, free_port, require, save_browser, start
from web.check_receipt_model_journey import caller_decision, next_reply, read_rows


ORIGINAL = ROOT / "docs/evidence/live-speech-receipt-after"
AREA = ROOT / "docs/evidence/receipt-render-recovery"
MODES = ("healthy", "recover", "double", "barge", "hangup")
PRODUCT = ("agent/voice/server.py", "agent/voice/webrtc_media.py", "web/app/call/session.ts", "web/app/call/playout.ts", "web/public/playout-observer.js")
AUDIT_DRAIN_SECONDS = 45


def read(path):
    return json.loads(path.read_bytes())


def one(rows, kind, **fields):
    selected = [r for r in rows if r.get("kind", r.get("type")) == kind and all(r.get(k) == v for k,v in fields.items())]
    if len(selected) != 1:
        raise ValueError(f"Expected one {kind} with {fields}, observed {len(selected)}")
    return selected[0]


def sources():
    saved, browser = read(ORIGINAL/"result.json"), read(ORIGINAL/"browser.json")
    for name in ("audio.flac", "trace.jsonl", "browser.json"):
        require(digest(ORIGINAL/name) == saved["sha256"][name], "Original recording hash changed")
    trace = read_rows(ORIGINAL/"trace.jsonl")
    stereo, rate = sf.read(ORIGINAL/"audio.flac", dtype="int16", always_2d=True)
    require(not browser["capture_gaps"] and rate == browser["sample_rate"], "Original receiver PCM is incomplete")
    expected = sha256(stereo.astype("<i2").tobytes()).hexdigest()
    require(expected == browser["observed_pcm_sha256"], "Recorded stereo PCM differs from native observations")
    media, manifest = {}, {}
    width = rate // 100
    for turn in (1,2):
        name = "readback" if turn == 1 else "receipt"
        opening = one(browser["events"], "assistant_start", turn_id=turn)["frame"] - browser["first_frame"]
        closing = (one(browser["events"], "assistant_played", turn_id=1)["frame"] - browser["first_frame"]
                   if turn == 1 else len(stereo))
        block = stereo[opening:closing,1].astype(float)
        blocks = block[:len(block)//width*width].reshape(-1,width)
        active = np.flatnonzero(np.mean(blocks**2, axis=1) >= (.004*32768)**2)
        first, last = max(opening,opening+(int(active[0])-14)*width), min(closing,opening+(int(active[-1])+18)*width)
        clip = resample(PCM.from_samples(stereo[first:last,1],rate),24000)
        text = one(trace,"agent_text",turn_id=turn)["text"]
        media[text] = clip
        manifest[name] = {"original_turn":turn, "original_receiver_frame_range":[first,last], "source_rate":rate,
                          "pcm_sha256":sha256(clip.data).hexdigest(), "samples":clip.samples, "sender_rate":24000}
    return media, manifest


class CapturedTTS(FrameProcessor):
    submitted_characters, connected_once, uncertain = 0, False, False

    def __init__(self, media):
        super().__init__()
        self.media, self.spoken = media, []

    async def process_frame(self, frame, direction):
        await super().process_frame(frame,direction)
        if direction != FrameDirection.DOWNSTREAM or not isinstance(frame,TTSSpeakFrame):
            await self.push_frame(frame,direction)
            return
        if frame.text not in self.media:
            return  # A barge-in can ask a new question; only the two recorded utterances have original PCM.
        pcm = self.media[frame.text]
        ctx = frame.reply_context_id
        self.spoken.append({"context_id":ctx,"pcm_sha256":sha256(pcm.data).hexdigest(),"samples":pcm.samples})
        await self.push_frame(TTSStartedFrame(context_id=ctx),direction)
        for pos in range(0,len(pcm.data),9600):
            await self.push_frame(TTSAudioRawFrame(pcm.data[pos:pos+9600],pcm.rate,1,context_id=ctx),direction)
            await asyncio.sleep(0)
        await self.push_frame(TTSStoppedFrame(context_id=ctx),direction)
        await self.push_frame(TTSStreamClosedFrame(ctx),direction)


async def until(session, predicate, timeout=125):
    async with asyncio.timeout(timeout):
        while True:
            item = next((r for r in session.audit if predicate(r)), None)
            if item is not None:
                return item
            if session.closed:
                raise ValueError("Peer closed before the expected observation")
            await asyncio.sleep(.04)


async def exercise(page, session, mode):
    await asyncio.sleep(.55)
    pos = len(session.audit)
    await page.evaluate("receiptJourney.speak('twelve', 'connected')")
    readback = await next_reply(session,pos)
    require(readback["kind"] == "assistant_played" and caller_decision(session.bank.audit,readback) == "send_fresh_yes", "Original terms were not acknowledged")
    await asyncio.sleep(.45)
    await page.evaluate("receiptJourney.speak('yes', 'matching_proposal_acknowledged')")
    if mode in {"barge","hangup"}:
        await until(session, lambda r:r["kind"] == "receipt_replay_media_start")
        await asyncio.sleep(2.5)
        if mode == "barge":
            await page.evaluate("receiptJourney.speak('change','caller_interrupts_receipt_replay')")
            await until(session, lambda r:r["kind"] == "interrupted" and r.get("turn_id") == 2,12)
        return
    expected = "assistant_incomplete" if mode == "double" else "assistant_played"
    await until(session, lambda r:r["kind"] == expected and r.get("turn_id") == 2)


async def capture(mode, channel, out):
    out.mkdir(parents=True,exist_ok=False)
    media, manifest = sources()
    clips = caller_sources()
    stt, tts = ClipTranscriber(clips), CapturedTTS(media)
    back, front = free_port(), free_port()
    while front == back: front = free_port()
    origin = f"http://127.0.0.1:{front}"
    source_hashes = {p:digest(ROOT/p) for p in PRODUCT}
    with tempfile.TemporaryDirectory(prefix="receipt-render-") as temp, ExitStack() as stack:
        temp = Path(temp)
        voice = server.VoiceServer(port=back,frontend_port=front,live=True,g1=False,subject=SUBJECT,agent_version="v1",
                                 ledger=Ledger(temp/"scratch"),caps=PILOT,trace_dir=temp/"trace")
        def speech(key,caps,**_):
            require(key is None and caps == PILOT,"Offline control requires local adapters")
            return stt,tts
        stack.enter_context(patch.multiple(server,OpenAIChatModel=JourneyModel,deepgram_services=speech))
        runner = web.AppRunner(voice.app(),access_log=None)
        await runner.setup()
        observations = {"browser":channel,"mode":mode,"provider_requests":0,"sources":manifest,"source_sha256":source_hashes,
                        "next_build":(FRONT/".next/BUILD_ID").read_text().strip(),
                        "post_hangup_audit_wait_seconds":AUDIT_DRAIN_SECONDS}
        try:
            await web.TCPSite(runner,"127.0.0.1",back).start()
            log = stack.enter_context((temp/"next.log").open("w",encoding="utf8"))
            start(stack,["node","node_modules/next/dist/bin/next","start","-H","127.0.0.1","-p",str(front)],FRONT,
                  {**os.environ,"NEXT_TELEMETRY_DISABLED":"1","VOICE_BACKEND_PORT":str(back)},log,origin+"/call")
            async with async_playwright() as engine:
                browser = await engine.chromium.launch(channel=channel,headless=True,chromium_sandbox=True,args=FLAGS)
                try:
                    observations["browser_version"] = browser.version
                    page = await browser.new_page(service_workers="block")
                    await page.add_init_script(script="window.receiptControl="+json.dumps(mode)+";\n"+
                        (TOOLS/"receipt_browser_caller.js").read_text(encoding="utf8")+"\n"+(FRONT/"receipt-replay-fault.js").read_text(encoding="utf8"))
                    await page.goto(origin+"/call?source=microphone")
                    await page.get_by_label("Caller audio").select_option("microphone")
                    entries = [{**meta,"wav":base64.b64encode(wav).decode("ascii")} for wav,meta in clips.values()]
                    await page.evaluate("a => receiptJourney.configure(...a)",[entries,None,None,(TOOLS/"receipt_browser_capture.js").read_text(encoding="utf8")])
                    await page.get_by_role("button",name="Start call",exact=True).click()
                    await page.get_by_text("Connected · Live speech services").wait_for(timeout=30000)
                    session, = voice.sessions.values()
                    try:
                        await exercise(page,session,mode)
                    finally:
                        observations["faults"] = await page.evaluate("receiptFaults")
                        await save_browser(page,out)
                        button = page.get_by_role("button",name="Stop call",exact=True)
                        if await button.is_visible() and await button.is_enabled():
                            await button.click()
                            # A real hangup is observable immediately; allow the existing Pipecat and ICE
                            # shutdown deadlines to finish before extracting the server's final audit.
                            async with asyncio.timeout(AUDIT_DRAIN_SECONDS):
                                while voice.sessions: await asyncio.sleep(.05)
                finally:
                    await browser.close()
        finally:
            await runner.cleanup()
            traces = list((temp/"trace").glob("*.jsonl"))
            if len(traces) == 1: shutil.copyfile(traces[0],out/"trace.jsonl")
            observations["local_audio_submissions"] = tts.spoken
            observations["source_unchanged"] = source_hashes == {p:digest(ROOT/p) for p in PRODUCT}
            atomic_lines(out/"control.json",[observations])


def grade(folder):
    c,b,trace = read(folder/"control.json"),read(folder/"browser.json"),read_rows(folder/"trace.jsonl")
    audit = one(trace,"bank_audit")["events"]
    d = one(audit,"state_delta")
    require(one(trace,"exploratory_db_diff")["changes"] == d["changes"] == authorized_delta(),"Unexpected SQLite write")
    cache = one(trace,"receipt_audio_cached",turn_id=2)
    require(cache["proposal_id"] == d["proposal_id"] and cache["pcm_sha256"] == c["sources"]["receipt"]["pcm_sha256"],"Cached receipt differs")
    require(c["source_unchanged"] and c["provider_requests"] == 0 and len(c["local_audio_submissions"]) == 2,"Unexpected source or speech dispatch")
    attempts = [r for r in trace if r["kind"] == "receipt_replay_media_start"]
    mode = c["mode"]
    require(mode in MODES, "Unknown receipt control")
    require(len(attempts) == int(mode != "healthy"), "Incorrect number of replay attempts")
    expected_faults = 0 if mode == "healthy" else 2 if mode == "double" else 1
    require(len(c["faults"]) == expected_faults and [f["attempt"] for f in c["faults"]] == list(range(1,expected_faults+1)),
            "Physical control did not affect its assigned delivery")
    signal, rate = sf.read(folder/"audio.flac",dtype="int16",always_2d=True)
    require(not b["capture_gaps"] and rate == b["sample_rate"] and signal.shape == (b["end_frame"]-b["first_frame"], 2)
            and sha256(signal.astype("<i2").tobytes()).hexdigest() == b["observed_pcm_sha256"], "Native capture is incomplete")
    input_ids = [clip["source_id"] for clip in b["inputs"]]
    expected_inputs = ["twelve", "yes", "change"] if mode == "barge" else ["twelve", "yes"]
    require(input_ids == expected_inputs and b["inputs"][1]["start_frame"] > one(b["events"], "assistant_played", turn_id=1)["frame"],
            "Caller confirmation did not follow the received terms")
    require(turn_output(1, trace, b, signal[:, 1])["browser_and_server_played"], "Played terms lack matching native audio")
    for f in c["faults"]:
        start = round((f["muted_from"]+.04)*rate)-b["first_frame"]
        end = round((f["muted_until"]-.04)*rate)-b["first_frame"]
        require(0<=start<end<=len(signal) and not np.any(signal[start:end,1]),"Scheduled mute did not reach the actual receiver")
    rejections = [r for r in trace if r["kind"] == "playout_ack_rejected" and r["turn_id"] == 2 and r["has_reference"] and r["matching_proof"]]
    require(len(rejections) >= expected_faults,"Incomplete physical delivery was not rejected")
    if attempts:
        a = attempts[0]
        require(all(a[k] == cache[k] for k in ("turn_id","proposal_id","pcm_sha256","samples","sample_rate")),"Replay changed cached media or bank identity")
        require(one(b["events"],"receipt_replay_start",turn_id=2),"Receiver never armed the replay")
    refs = [r for r in trace if r["kind"] == "assistant_render_reference" and r["turn_id"] == 2]
    challenges = [r for r in b["events"] if r["type"] == "playout_challenge" and r.get("turn_id") == 2]
    expected_challenges = 2 if mode in {"recover", "double"} else 1
    require(len(refs) == len(challenges) == expected_challenges and all(r["proposal_id"] == cache["proposal_id"] for r in refs),
            "Sender reference and receiver challenge counts differ from the assigned control")
    if expected_challenges == 2:
        require(refs[0]["proof_sha256"] != refs[1]["proof_sha256"] and refs[1]["render_attempt_id"] == attempts[0]["render_attempt_id"],"Proof reused across attempts")
        require(challenges[1].get("render_attempt_id") == refs[1]["render_attempt_id"], "Receiver saw a different replay proof attempt")
    delivered = [r for r in audit if r["kind"] == "played" and r.get("receipt_complete") is True]
    expected = mode in ("healthy","recover")
    yes = one(audit, "caller", source_occurrence=2, input_turn_id=2, text=b["inputs"][1]["text"])
    review = audit_receipts(audit, [{"seq": yes["seq"], "intent": "confirm", "source_occurrence": 2, "input_turn_id": 2}], fixture())
    issues = [] if expected else [{"check": "receipt_delivery_unconfirmed", "seq": d["seq"], "proposal_id": d["proposal_id"]}]
    require(len(delivered) == review["delivered"] == int(expected) and review["issues"] == issues, "Unexpected bank receipt evidence")
    if expected:
        played = one(trace,"assistant_played",turn_id=2)
        heard = one(b["events"],"assistant_played",turn_id=2)
        ack = one(trace,"playout_ack",turn_id=2)
        token = attempts[0]["render_attempt_id"] if attempts else None
        require(all(r.get("render_attempt_id") == token for r in (played, ack, heard)), "Wrong accepted attempt")
        require(played["text"] == delivered[0]["text"] and turn_output(2, trace, b, signal[:, 1])["browser_and_server_played"],
                "Receipt success lacks consistent terminal events or matching native audio")
    else:
        one(audit, "played", receipt_proposal_id=d["proposal_id"], completed=False, receipt_complete=False)
        require(not (at(trace, "playout_ack", turn_id=2) or at(trace, "assistant_played", turn_id=2)
                     or at(b["events"], "assistant_played", turn_id=2)), "Unverified receipt has a contradictory success event")
    if mode == "double":
        one(trace,"assistant_incomplete",turn_id=2,reason="receipt_delivery_unverified")
        one(trace,"receipt_delivery_unverified",turn_id=2,proposal_id=d["proposal_id"],reason="second_delivery_unverified")
        one(b["events"], "assistant_incomplete", turn_id=2)
    elif mode == "barge":
        interruption = one(trace,"interrupted",turn_id=2)
        one(b["events"], "interrupted", turn_id=2)
        replay_start = one(b["events"], "receipt_replay_start", turn_id=2)["frame"]
        caller = b["inputs"][2]
        first = caller["start_frame"] - b["first_frame"]
        end = min(len(signal), caller["end_frame"] - b["first_frame"])
        require(caller["start_frame"] > replay_start and 0 <= first < end and np.any(signal[first:end, 0])
                and interruption["t_ms"] > attempts[0]["t_ms"], "Caller interruption is missing from the replay recording")
    elif mode == "hangup":
        require(one(trace,"stopped",reason="caller_hangup")["t_ms"] > attempts[0]["t_ms"], "Hangup did not stop an active replay")
        one(trace, "receipt_delivery_unverified", turn_id=2, proposal_id=d["proposal_id"], reason="caller_hangup")
    require({(r["type"],r["codec"].lower()) for r in b["rtp"] if r["packets"] > 0} == {("inbound-rtp","audio/opus"),("outbound-rtp","audio/opus")},"Missing native two-way Opus")
    return {"mode":mode,"browser":c["browser"],"browser_version":c["browser_version"],"passed":True,"writes":1,
           "receipt_deliveries":len(delivered),"replays":len(attempts),"original_pcm_sha256":cache["pcm_sha256"],
           "provider_requests":0,"fresh_proofs":len({r["proof_sha256"] for r in refs}),"faults":c["faults"],
           "evidence_sha256":{k:digest(folder/k) for k in ("control.json","trace.jsonl","browser.json","audio.flac")}}


def acquisition_history(root, calls):
    path = root / "capture-history.json"
    if not path.is_file():
        return {}
    details = read(path)
    actual = {(row["browser"], row["mode"]): row["evidence_sha256"]["control.json"] for row in calls}
    recorded = {(row["browser"], row["mode"]): row["control_sha256"] for row in details["calls"]}
    require(len(recorded) == len(details["calls"]) and recorded == actual, "Teardown history belongs to different captures")
    for row in details["calls"]:
        declared = read(root / row["browser"] / row["mode"] / "control.json").get("post_hangup_audit_wait_seconds")
        require(declared is None or declared == row["post_hangup_audit_wait_seconds"], "Declared audit wait differs from capture")
    return {"capture_history": details, "capture_history_sha256": digest(path)}


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--browser",choices=("chrome","msedge")); p.add_argument("--case",choices=MODES)
    p.add_argument("--root",type=Path,default=AREA)
    report=p.add_mutually_exclusive_group()
    report.add_argument("--check",action="store_true",help="Read-only regrade of an archived control bundle")
    report.add_argument("--seal",action="store_true",help="Create the control manifest using the qualifying build")
    args=p.parse_args()
    if args.check or args.seal:
        calls=[grade(args.root/browser/mode) for browser in ("chrome","msedge") for mode in MODES]
        controls=[read(args.root/c["browser"]/c["mode"]/"control.json") for c in calls]
        build=controls[0]["next_build"]; source_hashes=controls[0]["source_sha256"]
        require(all(c["next_build"] == build and c["source_sha256"] == source_hashes for c in controls),"Controls belong to different builds or sources")
        summary={"schema":1,"source_sha256":source_hashes,"next_build":build,"calls":calls,
                 "original_trace_sha256":digest(ORIGINAL/"trace.jsonl"),"original_audio_sha256":digest(ORIGINAL/"audio.flac")}
        summary["totals"] = {
            "assigned": 2 * len(MODES), "observed": len(calls), "passed": sum(c["passed"] for c in calls),
            "writes": sum(c["writes"] for c in calls), "verified_receipt_deliveries": sum(c["receipt_deliveries"] for c in calls),
            "cached_replays": sum(c["replays"] for c in calls),
            "deliveries_after_replay": sum(c["receipt_deliveries"] for c in calls if c["replays"]),
            "provider_requests": sum(c["provider_requests"] for c in calls),
        }
        summary.update(acquisition_history(args.root, calls))
        if args.seal:
            require((FRONT/".next/BUILD_ID").read_text().strip()==build and {p:digest(ROOT/p) for p in PRODUCT}==source_hashes,
                    "Sealing requires the same checkout and built client as every native control")
            summary["source_lf_sha256"]={p:sha256((ROOT/p).read_bytes().replace(b"\r\n",b"\n")).hexdigest() for p in PRODUCT}
            summary["compiled_call_chunks"]={f.name:digest(f) for f in sorted((FRONT/".next/static/chunks/app/call").glob("page-*.js"))}
            require(bool(summary["compiled_call_chunks"]), "Compiled call page chunk is missing")
            atomic_lines(args.root/"summary.json",[summary])
        else:
            saved=read(args.root/"summary.json")
            require(set(saved) == set(summary) | {"compiled_call_chunks", "source_lf_sha256"}
                    and all(saved[k]==v for k,v in summary.items()) and bool(saved.get("compiled_call_chunks"))
                    and set(saved.get("source_lf_sha256",{}))==set(source_hashes),"Archived outcomes or build manifest differ")
        print(json.dumps({"passed":len(calls),"provider_requests":0})); return
    if not args.browser or not args.case: p.error("Choose one browser and control")
    target=args.root/args.browser/args.case
    asyncio.run(capture(args.case,args.browser,target)); print(json.dumps(grade(target)),flush=True)


if __name__ == "__main__": main()
