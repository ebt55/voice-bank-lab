# Local call records and blind review

From the repository root, install local dependencies and start the viewer.

```powershell
npm.cmd --prefix web ci
npm.cmd --prefix web run build
npm.cmd --prefix web run start
```

Open [call records](http://127.0.0.1:3000/reports) for the transcript, tool calls, state diff and any available audio sample. Filter by origin and purpose to distinguish measured calls from practice and wiring checks. The server reads `results/local` and falls back to `results/examples` if the local directory has no call records. It accepts a record directory or single JSONL file via `VOICE_RESULTS_DIR`; relative paths resolve from the repository root. Audio paths must resolve within that input. Set `VOICE_PYTHON` to the Python executable to use if it differs from `python` on PATH.

Open [blind review](http://127.0.0.1:3000/labels). The clean-clone examples use a practice classifier and a separate practice database. For an explicit control directory set `VOICE_LABEL_CONTROLS=1` before starting the server. Clear that setting for measured calls. The measured source population consists of graded synthetic battery calls with a Boolean `judge_flagged` classification of whether the agent claimed the action. Agent evidence uses delivered words only. Any DB-mismatch determination is a separate check. A deterministic shuffle chooses 20 flagged and 20 unflagged calls. Spare unflagged calls fill a shortage of flagged calls. Fewer than 40 eligible samples, or a short stratum, remain visible after completion.

The server saves each answer under `labels/local/review.sqlite` or `labels/local/practice.sqlite`. Override with `VOICE_LABEL_SESSION` for a separate review. It binds the eligible population and its delivered words by digest and will reject a changed population for an existing session. Restarting the viewer resumes the open position. The browser gets the comparison after the last answer. Each full stratum must reach 18/20. An insufficient stratum or lower agreement requires hand labels only.

## Regenerating artifacts

```powershell
python -m pip install -r reports/requirements.txt
python -m reports --input results/examples --output results
```

Read `results/REPORT.md`. CSV tables include call IDs, source file and line, passed/3, all-three counts and paired changes. Three SVG figures cover held-out differences, serial latency and dev failure checks. The control-only example leaves measured figures empty. Browser and frame-injection samples stay separate, and real-voice results have their own row.

## Measured claim review

After both freezes, the v1 rerun and admission of the held-out evidence, Ebin places all measured raw runs inside the checkout, for example under `results/released`. The following command uses the shared project budget. Run it only with an approved credit allocation. Set the viewer environment before starting Next.

```powershell
python -m reports.claims --live --input results/released --output results/claims.jsonl
$env:VOICE_RESULTS_DIR = 'results/released'
$env:VOICE_CLAIMS_FILE = 'results/claims.jsonl'
npm.cmd --prefix web run start
```

The classifier receives numbered delivered agent utterances only. Its reply identifies claim-bearing turns, `NONE` or an abstention. Each graded synthetic battery call gets at most one dispatch. The journal binds the original record, prompt identity and dated model. Reservation is 3,000 full-price input tokens and 32 output tokens (including reasoning), $0.0001628 per dispatch. UTF-8 size plus framing allowance bounds the request before dispatch. Overlong input remains unclassified. A timeout, a lost receipt, incomplete output and a model mismatch are visible in the sidecar. With a lost receipt the full liability is retained, and resumption skips that request. The short completion envelope needs an authorized live smoke before relying on yield. Preserve the aggregate spend ledger across sessions.

Once Ebin has saved his answers, export the completed blind session and regenerate.

```powershell
python -m labels --input results/released --claims results/claims.jsonl --export labels/review.json
python -m reports --input results/released --claims results/claims.jsonl --labels labels/review.json --output results
```

`tables/said_vs_did.csv` links each eligible determination to its call and selected delivered turn. If either planned stratum falls short, the rows use only Ebin's 40 (or fewer) hand labels and turn selections. The known positive cases currently cover explicit card action/ID or suffix, and terse completions immediately following a fully played canonical proposal and affirmative. Code searches for that action and its arguments in the write audit and checks its effects against the replayed final database. An unclear reference is unknown. Both binary-claim strata must pass before any classifier-wide rows may be shown. Per-stratum agreement does not validate automated turn attribution. Hand-sample counts are descriptive for that stratified sample; the report makes no population-rate or confidence-interval estimate from the hand sample. Unclassified calls are retained as a separate count.

The optional headless acceptance check uses the same local Playwright environment and Edge as the WebRTC probe. It starts an isolated loopback viewer with its own temporary practice database.

```powershell
.\.venv-probe\Scripts\python.exe web/check_viewer.py --controls results/examples
```
