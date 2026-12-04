"""Recheck the historical live receiver's rejected receipt proof against its archived stereo waveform and Opus reference."""

import argparse
from hashlib import sha256
import json
from pathlib import Path

import numpy as np
import soundfile as sf

from agent.voice.webrtc_media import RenderReference


ROOT = Path(__file__).resolve().parents[1]
ORIGINAL = ROOT / "docs/evidence/live-speech-receipt-after"


def analyze(folder=ORIGINAL):
    load = lambda name: json.loads((folder/name).read_bytes())
    result, browser = load("result.json"), load("browser.json")
    for name in ("audio.flac", "trace.jsonl", "browser.json"):
        if sha256((folder/name).read_bytes()).hexdigest() != result["sha256"][name]:
            raise ValueError("Retained file differs from the original digest")
    trace = [json.loads(r) for r in (folder/"trace.jsonl").read_bytes().splitlines()]
    stereo, hz = sf.read(folder/"audio.flac",dtype="int16",always_2d=True)
    if browser["capture_gaps"] or sha256(stereo.astype("<i2").tobytes()).hexdigest() != browser["observed_pcm_sha256"]:
        raise ValueError("Unverified or incomplete receiver samples")
    width = hz//100
    windows = stereo[:len(stereo)//width*width,1].astype(float).reshape(-1,width)
    activity = np.mean(windows**2,axis=1) >= (.004*32768)**2
    turns = []
    for turn in (1,2):
        def single(rows, kind):
            matches = [e for e in rows if e.get("kind",e.get("type")) == kind and e.get("turn_id") == turn]
            if len(matches) != 1: raise ValueError(f"Expected one {kind} for turn {turn}")
            return matches[0]
        sender = single(trace,"assistant_render_reference")
        stream = single(trace,"tts_stream")
        ack = single(trace,"playout_ack" if turn == 1 else "playout_ack_rejected")
        proof = RenderReference(**{k:sender[k] for k in ("span_ms","tail_ms","active_ms","regions","sender_idle_ms")})
        accepted = proof.matches(ack)
        if accepted != (turn == 1): raise ValueError("Original acceptance decision changed")
        client_start = single(browser["events"],"assistant_start")
        client_challenge = single(browser["events"],"playout_challenge")
        start = client_start["frame"]-browser["first_frame"]
        client_elapsed = (client_challenge["frame"]-client_start["frame"])*1000/hz
        client_wall = client_challenge["performance_ms"]-client_start["performance_ms"]
        end = single(browser["events"],"assistant_played")["frame"]-browser["first_frame"] if turn == 1 else len(stereo)
        indexes = np.flatnonzero(activity[start//width:end//width])+start//width
        heard = activity[indexes[0]:indexes[-1]+1]
        sent = np.zeros(sender["span_ms"]//10,dtype=bool)
        for left,right in sender["active_runs_ms"]: sent[left//10:right//10]=True
        offsets = []
        for pos in range(0,len(heard)-240+1,150):
            lo=max(0,pos-230); hi=min(len(sent)-240,pos+230)
            candidates=np.lib.stride_tricks.sliding_window_view(sent[lo:hi+240],240)
            loss=np.mean(candidates!=heard[pos:pos+240],axis=1); pick=int(np.argmin(loss))
            offsets.append({"receiver_ms":pos*10,"best_sender_offset_ms":(lo+pick-pos)*10,"unequal_fraction":round(float(loss[pick]),4)})
        counted_regions = ack["observed_activity_regions_ms"]
        unequal = sum(abs((counted_regions[i] if i<len(counted_regions) else 0) - (sender["regions"][i] if i<len(sender["regions"]) else 0)) > 40
                       for i in range(max(len(counted_regions),len(sender["regions"]))))
        total = stream["samples"]; rate = stream["sample_rate"]
        turns.append({"turn":turn,"original_accepted":accepted,"sender_span_ms":sender["span_ms"],"sender_active_ms":sender["active_ms"],
                 "sender_tail_ms":sender["tail_ms"],"sender_track_idle_ms":sender["sender_idle_ms"],"tts_duration_ms":round(total*1000/rate,3),
                 "tts_lead_ms":round(stream["source_signal"]["first_sample"]*1000/rate,3),
                 "tts_tail_ms":round((total-stream["source_signal"]["last_sample"])*1000/rate,3),
                 "sender_encoded_lead_ms":((total+rate//100-1)//(rate//100)+3)*10+sender["sender_idle_ms"]-sender["span_ms"]-sender["tail_ms"],
                 "receiver_first_signal_after_start_ms":round((int(indexes[0])*width-start)*1000/hz,3),
                 "receiver_flac_span_ms":len(heard)*10,"receiver_flac_active_ms":int(heard.sum())*10,
                 "reported_span_ms":ack["observed_signal_span_ms"],"reported_active_ms":ack["active_audio_ms"],
                 "reported_tail_ms":ack["observed_tail_ms"],"reported_elapsed_ms":ack["observed_audio_ms"],
                 "regional_differences_over_40ms":unequal,"sender_regions":len(sender["regions"]),"receiver_regions":len(counted_regions),
                 "ack_server_ms":ack["t_ms"],"start_to_challenge_server_ms":round(sender["t_ms"]-single(trace,"assistant_start")["t_ms"],3),
                 "start_to_challenge_browser_audio_ms":round(client_elapsed,3),"start_to_challenge_browser_wall_ms":round(client_wall,3),
                 "relative_browser_clock_difference_ms":round(client_elapsed-client_wall,3),"window_alignment":offsets})
    return {"schema":1,"source_sha256":{n:result["sha256"][n] for n in ("audio.flac","browser.json","trace.jsonl")},"turns":turns,
            "observed_stereo_seconds":len(stereo)/hz,"capture_gaps":browser["capture_gaps"],"final_rtp_counters_available":bool(browser["rtp"]),
            "deadline_ms":next(e["t_ms"] for e in trace if e["kind"]=="playout_check" and e["reason"]=="deadline"),
            "disconnect_ms":next(e["t_ms"] for e in trace if e["kind"]=="stopped"),"database_writes":result["writes"],"original_passed":result["passed"]}


if __name__ == "__main__":
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output",type=Path)
    args=parser.parse_args()
    report=analyze()
    if args.output: args.output.write_text(json.dumps(report,indent=2)+"\n",encoding="utf-8",newline="\n")
    else: print(json.dumps(report))
