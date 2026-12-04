import asyncio
from collections import Counter
from hashlib import sha256
from itertools import groupby
import json
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[3]))
from battery.audio.pcm import PCM
from agent.voice.core import INPUT_RATE, VAD_START, VAD_STOP
from pipecat.audio.vad.silero import SileroVADAnalyzer
from pipecat.audio.vad.vad_analyzer import VADParams, VADState
from pipecat.audio.volume import VOLUME_WINDOW_SECS
from pipecat import __version__

probe = Path(sys.argv[1])
outfile = Path(sys.argv[2])
checks = [json.loads(s) for s in (probe / "checks.jsonl").read_text(encoding="utf8").splitlines()]
clean = {r["expected_text"]:r for r in checks if r.get("condition") == "clean"}
targets = ["yes", "go ahead", "i confirm", "yes i confirm", "haan kar dijiye", "\u0939\u093e\u0901 \u0915\u0930 \u0926\u0940\u091c\u093f\u090f"]
def load(row):
    data = (probe / row["wav"]).read_bytes()
    assert sha256(data).hexdigest() == row["wav_sha256"]
    w = PCM.from_wav(data)
    assert w.rate == INPUT_RATE
    return w.data
def longest(flags):
    return max((sum(1 for _ in g) for key,g in groupby(flags) if key), default=0)
async def score(clip, prefix):
    v=SileroVADAnalyzer(sample_rate=INPUT_RATE,params=VADParams(start_secs=VAD_START,stop_secs=VAD_STOP))
    v.set_sample_rate(INPUT_RATE)
    confidence=[]
    volumes=[]
    conf=v.voice_confidence
    volume=v._get_smoothed_volume
    def measured_conf(buf):
        n=conf(buf)
        confidence.append(n.item() if hasattr(n, "item") else float(n))
        return n
    def measured_volume(buf):
        n=volume(buf)
        volumes.append(float(n))
        return n
    v.voice_confidence=measured_conf
    v._get_smoothed_volume=measured_volume
    stream = prefix+clip+bytes(2*INPUT_RATE)
    active = False
    onset = end = None
    try:
        for s in range(0, len(stream),640):
            block=stream[s:s+640]
            state=await v.analyze_audio(block)
            timestamp=(s+len(block)-len(prefix))/32
            if state is VADState.SPEAKING and not active:
                active=True
                if timestamp>0 and onset is None: onset=timestamp
            elif state is VADState.QUIET and active:
                active=False
                if timestamp>0 and onset is not None and end is None: end=timestamp
        i=len(prefix)//(2*512)
        c=[x>=v.params.confidence for x in confidence[i:]]
        vol=[x>=v.params.min_volume for x in volumes[i:]]
        both=[a and b for a,b in zip(c,vol,strict=True)]
        return {"onset_ms":onset,"end_ms":end,"threshold_windows":v._vad_start_frames,
                "max_confidence_windows":longest(c),"max_volume_windows":longest(vol),
                "max_joint_windows":longest(both),"first_volume_window":next((j+1 for j,b in enumerate(vol) if b),None)}
    finally: await v.cleanup()
async def main():
    prev=load(clean["yes i confirm"])
    prev += bytes((-len(prev))%640) + bytes(2*INPUT_RATE)
    cases={"cold":b"","quiet_320ms":bytes(10240),"quiet_1s":bytes(32000),
           "quiet_2s":bytes(64000),"previous_yes_i_confirm_then_1s_quiet":prev}
    result=[]
    for phrase in targets:
        r=clean[phrase]
        clip=load(r)
        result.append({"check":r["check"], "phrase":phrase,"wav_sha256":r["wav_sha256"],
                       "duration_ms":len(clip)/32,"live_timeline":r["timeline"],
                       "contexts":{label:await score(clip,prefix) for label,prefix in cases.items()}})
    out={"pipecat":__version__,"input_rate":INPUT_RATE,"frame_ms":20,"silero_window_ms":32,
         "volume_window_seconds":VOLUME_WINDOW_SECS,"start_seconds":VAD_START,"stop_seconds":VAD_STOP,
         "source_plan":json.loads((probe/"plan.jsonl").read_text(encoding="utf8"))["batch"],"cases":result}
    outfile.write_text(json.dumps(out,ensure_ascii=True,separators=(",",":")),encoding="utf8")
    for r in result: print(r["check"],[(k,v["onset_ms"],v["max_joint_windows"]) for k,v in r["contexts"].items()])
asyncio.run(main())
