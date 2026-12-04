"""Run the post-v1 paired and dev queues through their shared speech priority boundaries."""

import argparse
from datetime import datetime, timezone
from pathlib import Path
import subprocess
import sys

from runner.awake import cutoff


def run_queues(args, run=subprocess.call):
    if not args.live or not 1<=args.workers<=4:
        raise ValueError("The measured postfreeze queues require --live and one to four workers")
    common = ["--workers",str(args.workers),"--live"]
    end = ["--stop-at",args.stop_at.isoformat()] if args.stop_at else []
    paired = ["-m","runner.paired","run","--v0-checkout",args.v0_checkout,"--pack",args.pack,
              "--cache",args.cache,"--out",args.out,*common,*end]
    dev = ["-m","runner","measure","--split","dev","--agent-version","v1"]
    luna = getattr(args, "luna", False)
    if luna:
        if not args.dev_cache:
            raise ValueError("Provide the separately sealed public development caller cache")
        host = str(Path(__file__).resolve().parents[1])
        revised = args.v1_checkout or host
        paired.extend(["--luna", "--v1-checkout", revised])
        dev = ["-m", "runner.paired_frozen", "dev", "--checkout", revised, "--version", "v1"]
    audio = [*dev,"--mode","audio",*common,*end]
    if luna:
        audio.extend(["--cache", args.dev_cache])
    pending = [paired,audio]
    # The existing runners pause at the combined -> clean -> single-factor barriers.
    # They use the original complete journals, so restarts never generate a new assignment.
    for _ in range(4):
        for command in pending.copy():
            if args.stop_at and datetime.now(timezone.utc)>=args.stop_at:
                return 75
            status = run([sys.executable,*command])
            if status==0:
                pending.remove(command)
            elif status!=75:
                return status
        if not pending:
            break
    if pending:
        return 75
    remaining = [[*dev,"--mode","text",*common,*end]]
    if not luna:
        remaining.append([*dev,"--mode","serial","--workers","1","--live",*end])
    for command in remaining:
        if args.stop_at and datetime.now(timezone.utc)>=args.stop_at:
            return 75
        status = run([sys.executable,*command])
        if status:
            return status
    return 0


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for field in ("v0-checkout","pack","cache","out"):
        parser.add_argument("--"+field,required=True)
    parser.add_argument("--workers",type=int,default=4)
    parser.add_argument("--luna", action="store_true", help="Run the supported paired text/direct-PCM study queues")
    parser.add_argument("--v1-checkout", help="Exact frozen v1 policy checkout on a separate evaluation host")
    parser.add_argument("--dev-cache", help="Sealed public development WAV cache for the supported queues")
    parser.add_argument("--stop-at",type=cutoff)
    parser.add_argument("--live",action="store_true",required=True)
    return run_queues(parser.parse_args())


if __name__=="__main__":
    raise SystemExit(main())
