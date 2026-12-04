"""Run eight local acoustic fixtures and preserve the observations behind the timing check."""
import argparse
import json
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from battery.scenario import load_scenario

CASES = ("wrong-term-during-long-readback", "challenge-emi-term-mid-sentence",
         "interrupt-reason-duplicate-not-fraud", "stop-payoff-and-read-balance")


def summarize(record):
    index, observation = next((i, t) for i, t in enumerate(record["latencies"]) if t.get("barge_timing"))
    agents = [t for t in record["transcript"] if t["role"] == "agent"]
    return {"scenario":record["scenario_id"], "transport":record["transport"], "clock":record["clock_origin"],
            "position":observation["barge_timing"], "scheduled_ms":observation["barge_scheduled_ms"],
            "injected_ms":observation.get("barge_injected_offset_ms"), "interrupted":observation["barge_interrupted"],
            "stop_ms":observation.get("barge_stop_ms"), "turn":observation["turn"],
            "playout_completed":agents[index]["completed"], "played_text":agents[index]["played_text"],
            "tts_stream":agents[index].get("tts_stream"),
            "caller_pcm_sha256":record["audio_sources"][index+1]["transport_pcm_sha256"],
            "caller_intent":record["caller_truth"][index+1]["intent"],
            "termination":record["termination"], "passed":record["grade"]["passed"]}


def evidence(rows):
    return {"schema":1, "level":"fake-tested", "command":"python tools/check_caller_timing.py --out .work/caller-timing",
            "denominator":"Four dev timing positions on each of two transports, one clean repetition per case.",
            "caveat":"Synthetic caller and agent tones. Direct offsets use the paced PCM clock. Browser offsets use "
                     "the first active input/output windows on the renderer clock. OS and human audibility are unmeasured.",
            "observations":rows}


def main():
    from agent.voice.battery import audio_call
    from agent.voice.serial import browser_call
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out",type=Path,default=ROOT/".work/caller-timing")
    args = parser.parse_args()
    args.out.mkdir(parents=True,exist_ok=True)
    rows = []
    for stem in CASES:
        case = load_scenario(ROOT / f"battery/scenarios/dev/dev-barge-{stem}.yaml")
        for client, options in ((audio_call,{"pace":True}), (browser_call,{})):
            record, _ = client(case,{"condition":"clean","repeat":1,"agent_version":"v0","purpose":"timing_fixture",
                                     "call_id":case["id"]}, cache_dir=args.out/"cache",output_dir=args.out,**options)
            (args.out / f"{case['id']}-{record['transport']}.json").write_text(json.dumps(record),encoding="utf8")
            rows.append(summarize(record))
            print(record["transport"], stem, record["termination"], flush=True)
    (args.out / "caller-timing.json").write_text(json.dumps(evidence(rows),indent=2)+"\n",encoding="utf8")
    return int(any(not r["passed"] or r["injected_ms"] is None
                   or r["playout_completed"] != (r["position"]=="after_end") for r in rows))


if __name__ == "__main__":
    sys.exit(main())
