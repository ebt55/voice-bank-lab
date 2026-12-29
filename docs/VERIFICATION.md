# Verify the voice agent locally

The [product walkthrough](media/bank-walkthrough.mp4) follows a card block and unblock, a purchase dispute and the checks behind each call. The [product overview](../README.md#run-it-locally) launches the local call page. To inspect recordings without installing dependencies, open the [listening room](listen.html) from disk. It distinguishes measured Chrome audio from scripted pronunciation illustrations. The three full-offer replays are available there as a separate regression case. [Walkthrough sources](media/README.md) · [Benchmark denominators](BENCHMARKS.md)

## Reproduce the ranking with Python alone

From the repository root, run the two commands below with Python 3.13. Both use the standard library. The first reads the public development records and anonymous blind vectors. It should report 136 complete public scenario pairs, 60 scenarios per blind wave, and wave 1 changes of −20.0 and −23.3 percentage points. The second recomputes the frozen paired tests, intervals and Holm corrections from the public vectors. The owner-held scenarios stay in their original custody. [Paired results](evidence/ranking-reversal.json) · [Frozen design and revisions](../battery/FREEZE.md)

```powershell
python -B -m tools.ranking_reversal --check
python -B -m tools.recompute_heldout_stats --check
```

## Install a checkout-local environment

For the audio, application and full-suite checks, use 64-bit Python 3.13, Git, and Node.js 22.13 or later with npm. On Windows, `.\run.cmd review` can bootstrap the environment with `uv`, install the locked web packages, build the workbench and run the offline review. Initial setup may fetch packages, speech weights or missing private Git revisions. Each clean candidate needs its own environment and `web/node_modules`. [Windows launcher](../tools/launch.py) · [CI environments](../.github/workflows/check.yml)

For manual installation on Windows, run the following in the checkout you intend to test. The Windows dependency lock includes SoundFile. The voice requirements supply faster-whisper, Pipecat, WebRTC and Playwright.

```powershell
py -3.13 -m venv .venv
$reviewPython = (Resolve-Path '.\.venv\Scripts\python.exe').Path
& $reviewPython -m pip install -r requirements.txt -r tools/probe/requirements-windows.txt -r requirements-voice.txt -r reports/requirements.txt
npm.cmd --prefix web ci --no-audit --no-fund
```

On Linux use `python3.13 -m venv .venv` and install the voice dependencies with their WebRTC transport constraints. The launcher and hosted Linux CI use the same pair as the Windows lock. Run the encrypted loopback test to check that the receiver sees the deliberately dropped Opus packets. The remaining examples use the Windows `$reviewPython` variable. [Core requirements](../requirements.txt) · [Frozen voice requirements](../requirements-voice.txt) · [Linux transport constraints](../tools/probe/constraints-linux-webrtc.txt) · [Windows lock](../tools/probe/requirements-windows.txt)

```sh
.venv/bin/python -m pip install -r requirements.txt -r requirements-voice.txt -r reports/requirements.txt -c tools/probe/constraints-linux-webrtc.txt soundfile==0.13.1 opentelemetry-proto==1.38.0
.venv/bin/python -m unittest tests.test_voice_panel_network.LoopbackPacketLossTests
npm --prefix web ci --no-audit --no-fund
```

The speech replay uses faster-whisper on CPU with int8 weights. A first-time install needs access to the English `base.en` and `small.en` models or a populated local model cache. To prepare them ahead of time, run the following once while downloads are available. For a disconnected review, start with those weights and dependencies already installed.

```powershell
& $reviewPython -c "from faster_whisper import WhisperModel; [WhisperModel(name, device='cpu', compute_type='int8') for name in ('base.en','small.en')]"
$env:HF_HUB_OFFLINE = '1'
```

## Check what was heard and what changed

In a fully installed public clone, `python -B -m tools.export_public_repo --verify` checks clean release ancestry, code fingerprints, evidence, and the runnable test groups. For a privacy-only check, run `python -B -m tools.check_secrets --strict-public --git-objects`. Both operate locally. [Verification implementation](../tools/export_public_repo.py)

The documented Windows live command was exercised end to end with placeholder keys. The backend reported live mode and Chrome loaded the microphone page with **Start call** enabled. The test stopped before a call, observed zero tickets and verified both loopback listeners closed. The serial Chrome panel separately exercised real speech and model services. [Launcher receipt](evidence/release-qualification/demo-launch.json) · [Measured calls](evidence/release-qualification/README.md)

The historical one-call receipt pilot has a portable launcher. Run `python -B -m tools.receipt_model_journey` from the installed checkout for a free dry plan. Its paid mode requires that checkout's existing credit-only ledger. The original driver keeps its home-relative installation label because its bytes are part of the frozen runtime. [Portable launcher](../tools/receipt_model_journey.py) · [Frozen file manifest](evidence/frozen-source-manifest.json)

| Command after installation | What it verifies |
| --- | --- |
| `& $reviewPython -B -m tools.showcase_audio --check` | Verifies the listening files against their stored recognizer inputs. The archive includes a Whisper record for all 34 shipped media files and an independent Nemotron record for 22, including both encodings of each new rupee illustration. [Audio inventory and transcripts](evidence/showcase-audio/README.md) |
| `& $reviewPython -B -m tools.check_currency_speech --check` | Checks the released audio crops, hashes, native currency evidence, original bank outcomes and two saved CPU replay verdicts. Use `--retranscribe` with cached English weights to hear the comparison through the recognizer again. The normalized offer verifies. The shortened offer heard as dollars is refused. [Originals and replay results](evidence/readback-number-fidelity/currency-replay.json) |
| `& $reviewPython -B -m tools.full_turn_replays --check` | Decodes all three complete receiver turns on CPU. It checks PCM digests, the recorded transcripts and each fresh simulated bank. Expected writes in repeat order are **0, 1, 1**. Each replay receives the same injected affirmative. |
| `& $reviewPython -B -m tools.slot06_evidence --check` | Checks the separate normalized principal against its archived audio, native audit, zero-write result and stored independent transcript. To run recognition again, add `--decoder` and `--model` with the local NeMo-Speech.cpp executable and matching Nemotron Q8_0 file. That path also uses FFmpeg. |
| `& $reviewPython -B -m tools.audit_public_readbacks --check` | Reclassifies the retained records by speech source, verifies the 28 live recordings among 96 screened and checks the Chrome/canary gates. The candidate verified **7/8** completed audits. The baseline verified **6/6** using its own gate. |
| `& $reviewPython -B -m tools.check_readback_fidelity --check` | Reproduces the earlier 16-second tail replay and its text-based normalized control. The complete-turn experiment is `tools.full_turn_replays` above. |
| `& $reviewPython -B -m tools.verify_public_smoke --check` | Regrades the ten distinct public v2.2 text calls from archived bank and caller data. Nine pass. One ended at its cost envelope. |
| `& $reviewPython -B -m tools.regrade_public_mutations --check` | Rebuilds the additive per-action report across the four public development arms, including missing evidence and unconsented specialist handoffs. The original task grades remain recorded. |
| `& $reviewPython -B -m tools.build_showcase_assets --check` | Verifies the archive manifest, audio durations and channels, source-derived results and the generated file reader. |

The historical report keeps the exact three local Whisper transcripts. A fresh install using two CPU threads printed different punctuation, currency spellings and comma grouping in repeats 2 and 3. The PCM, numeric values, term and date, and all three bank decisions agreed. The verifier reports changed wordings and checks those transaction facts. Add `--show-transcripts` to inspect the fresh decodes. The reference used faster-whisper 1.2.1 and CTranslate2 4.9.1 with the `base.en` revision `3d3d5dee` and `small.en` revision `d1d751a5`.

In the earlier 16-second replay, the saved primary transcript ends “Do you confirm?” and some CPUs return “You confirm?” The old diagnostic also printed `INR` for a fragment whose recorded currency was `UNKNOWN`. The verifier reports either difference explicitly and checks the complete monetary evidence and bank decision. [Historical replay check](../tools/check_readback_fidelity.py)

The original historical loan opened with ₹1,756.23 interest after the recorded voice rendered ₹756.23. The separate slot 6 case concerns a normalized ₹14,635.24 principal. The primary and fallback Whisper transcripts and the independent Nemotron transcript disagree with that principal. Blinded listener adjudication remains open. [Original database result](evidence/live-confirmation-boundary-followup/public-voice-boundary-followup-r1-clean/result.json) · [Full-turn results](evidence/readback-number-fidelity/full-turns.json) · [Slot 6 evidence and decoder identity](evidence/readback-number-fidelity/slot-06.json)

## Check the public cohorts

These commands review previously acquired public data. The compressed development calls and Chrome slot archives contain the grades and state evidence used by the checks. The v2.2 Chrome plan had 40 assignments. Only slots 1–20 ran. The historical dev commands below retain the original JSON field `unauthorized_writes`. It counts writes on *calls* with an authorization-class failure. Use `tools.regrade_public_mutations --check` for an action’s own authorization and for handoffs.

```powershell
& $reviewPython -B -m runner.paired_dev_text review
& $reviewPython -B -m runner.v2_eval dev-text --review --batch dev-140-text-v2
& $reviewPython -B -m runner.v2_eval dev-text --review --batch dev-140-text-v2-r2
& $reviewPython -B -m tools.chrome_misbehaving_benchmark --check
& $reviewPython -B -m tools.v2_chrome_benchmark --check
& $reviewPython -B -m tools.v2_chrome_benchmark --check --summary-out docs/evidence/chrome-misbehaving-benchmark-v22/summary.json --slots-out docs/evidence/chrome-misbehaving-benchmark-v22/slots.json
```

The 1,920-call fresh-caller study publishes one row per call without the scripts. These commands rebuild its report from those rows and check the rerun plan and the later analyses that need only public data. [What each file holds](evidence/fresh-study/README.md)

```powershell
& $reviewPython -B -m tools.fresh_study_report docs/evidence/fresh-study/anonymous-slots-corrected.json
& $reviewPython -B -m tools.fresh_study_posthoc check
& $reviewPython -B -m tools.fresh_cap_headroom check
& $reviewPython -B -m tools.fresh_rerun_prereg --check
```

The matched-input diagnostic enrolls 13 public scenarios, two frozen policies and three inputs per scenario. Its 78 assignments are a separate public study. In `docs/evidence/matched-input/`, the report uses `recognized.json`, `simulator-records.jsonl.gz` and `results.json`. Run `python -B -m runner.matched_input_pilot check` to regrade all 78 terminal records and reproduce the paired outcomes and first recorded divergences. Run `python -B -m tools.matched_input_accounting --check` for the cost arithmetic. [Matched-input report](evidence/matched-input/README.md) [Prospective speech protocol](evidence/matched-input/protocol.json) · [Assignment order](evidence/matched-input/assignments.json) · [Analysis implementation](../tools/summarize_matched_input.py)

## Run the reviewer suite

Opening the listening room and running the standard-library ranking checks work before installing any speech models. For all runnable reviewer groups, install the Python packages, the web packages and both Whisper models first.

Inside a compact candidate, `python -B -m tools.verify_frozen_archive` checks the 100 shared files, the release-v2 source and the 12 historical v2 policy/evaluator files in its included `docs/evidence/frozen-v2-policy-source.zip`. These 12 files reproduce the separate frozen-v2 digest beginning `27046570`. A custodian can also compare a separately obtained historical tag tar with `--tag` and `--archive`. [Source verification procedure](PUBLIC-RELEASE-PLAN.md#compare-the-frozen-source-independently)

With dependencies and speech weights already installed, run `& $reviewPython -B -m tools.review_gate` directly. The gate records per-group logs and `.work/review/summary.json` inside this checkout. Read `planned`, `executed`, `passed`, `failed`, `skipped` and `pending` together. The Python group records its own test count. Inspect each skipped entry for its reason. The full private checkout can exercise historical recordings and acquisition history. With the dependencies installed, the compact candidate runs 16 of the 33 groups. Fourteen other groups require the original bulky recordings and three require private Git history. Both the Python environment and web packages are local to the candidate. The English speech models may come from an existing machine cache. [Review gate](../tools/review_gate.py) · [Candidate and archive verification](PUBLIC-RELEASE-PLAN.md)

To verify the reviewer in a real installed Chrome browser, run `& $reviewPython -B web/check_showcase.py`. It checks the file reader at 1440×900, 390×844 and 320×740, including real playback, stop, tab navigation, caption cues and local source links. To inspect the static build, run the commands below and open the loopback address. Stop the local server with Ctrl+C. [Browser check](../web/check_showcase.py)

```powershell
npm.cmd --prefix web run build:static
& $reviewPython -m http.server 3400 --bind 127.0.0.1 --directory web/out
```

Open the loopback preview after starting the server above. The product walkthrough and its Windows setup instructions are also available directly from the checkout. [Local reviewer preview](http://127.0.0.1:3400/showcase/) · [Run the bank demo](../README.md#run-it-locally)

For the optional banking workbench, `.\run.cmd demo-v2 --dry-run` checks the wiring and `.\run.cmd demo-v2 --room-noise-check` exercises the local VAD boundary. `.\run.cmd demo-v2` defaults to fake services with tone-only output. A local auditor can reject an unaudited simulated change. The archived recordings above provide actual speech for listening. [Demo entry point](../tools/v2_live_demo.py)
