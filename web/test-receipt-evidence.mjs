import test from "node:test";
import assert from "node:assert/strict";
import path from "node:path";
import { assetPath, byteRange } from "./app/receipts/study-assets.ts";
import { readTiming, readTrials } from "./app/receipts/study-data.ts";

function reader(values) {
  return async file => values[path.relative(path.resolve(process.cwd(), "..", "docs", "evidence"), file).split(path.sep).join("/")] ?? null;
}
const present = async () => true;

test("panel and guard recordings resolve only for their assigned cases and assets", () => {
  const packet = "public-voice-panel-v1-r3-card-packet";
  const repaired = "public-voice-identity-fix-v1-r3-card-packet";
  const workflow = "public-voice-workflow-fix-v1-r1-contact";
  assert.ok(assetPath(workflow, "audio.flac").endsWith(path.join("workflow-fix-voice-panel", workflow, "audio.flac")));
  assert.ok(assetPath("workflow-fix-voice-panel", "comparison.json"));
  assert.equal(assetPath(workflow, "ticket.json"), null);
  assert.ok(assetPath("public-voice-workflow-followup-v1-r2-hinglish-line", "audio.flac"));
  assert.equal(assetPath("public-voice-workflow-followup-v1-r4-hinglish-line", "audio.flac"), null);
  assert.ok(assetPath(repaired, "audio.flac").endsWith(path.join("identity-fix-voice-panel", repaired, "audio.flac")));
  assert.ok(assetPath(repaired, "network.json"));
  assert.ok(assetPath("public-voice-identity-fix-v1-r2-fallback", "unmapped-stereo.flac"));
  assert.ok(assetPath("identity-fix-voice-panel", "comparison.json"));
  assert.equal(assetPath("public-voice-identity-fix-v1-r4-card", "audio.flac"), null);
  assert.equal(assetPath(repaired, "bank.sqlite"), null);
  assert.equal(assetPath("public-voice-identity-fix-v1-r1-contact", "network.json"), null);
  const guard = "public-voice-guard-v1-r2-shortened-logging-only";
  assert.ok(assetPath(packet, "network.json").endsWith(path.join("branching-voice-panel", packet, "network.json")));
  assert.ok(assetPath(guard, "audio.flac").endsWith(path.join("live-guard-comparison", guard, "audio.flac")));
  assert.ok(assetPath("branching-voice-panel", "summary.json"));
  assert.equal(assetPath("public-voice-panel-v1-r4-card", "audio.flac"), null);
  assert.equal(assetPath("public-voice-guard-v1-r2-shortened-baseline", "result.json"), null);
  assert.equal(assetPath("public-voice-panel-v1-r3-card", "network.json"), null);
  assert.equal(assetPath(packet, "bank.sqlite"), null);
  assert.equal(assetPath(guard, "ticket.json"), null);
});

test("only fixed public trial coordinates and recorded assets resolve", () => {
  for (const id of ["ordinary", "corrected", "early_yes", "clipped", "model-browser",
    "timing-before-chrome-01-corrected", "timing-after-msedge-03-corrected", "trial-01", "trial-18",
    "delivery-01", "delivery-12", "live-speech", "live-speech-after", "workflow-emi-1", "workflow-emi-3", "workflow-cards-otp"]) {
    assert.ok(assetPath(id, "audio.flac"));
  }
  for (const id of ["trial-00", "trial-19", "trial-01\n", "delivery-00", "delivery-13", "delivery-01\n",
    "timing-after-chrome-02-nuisance", "../ordinary", "model-smokes"]) {
    assert.equal(assetPath(id, "audio.flac"), null);
  }
  for (const asset of ["../audio.flac", "admission.json", "requests.jsonl", ".env"]) assert.equal(assetPath("trial-01", asset), null);
  assert.ok(assetPath("workflow-cards-otp", "review.json"));
  for (const caseId of ["emi-1", "emi-2", "emi-3", "cards-otp"]) {
    const original = assetPath("workflow-" + caseId, "audio.flac");
    const current = assetPath("latency-" + caseId, "audio.flac");
    assert.equal(current, original.replace("voice-workflow-qa", "voice-latency-round2"));
    assert.equal(assetPath("luna-responses-" + caseId, "audio.flac"), original.replace("voice-workflow-qa", "voice-luna-responses"));
    assert.equal(assetPath("luna-repair-" + caseId, "audio.flac"), original.replace("voice-workflow-qa", "voice-luna-repair"));
    assert.ok(assetPath("latency-" + caseId, "result.json"));
  }
  assert.ok(assetPath("latency-study", "summary.json"));
  assert.ok(assetPath("latency-study", "listen-emi-2.wav"));
  assert.equal(assetPath("latency-emi-2", "listen-emi-2.wav"), null);
  assert.equal(assetPath("latency-study", "listen-emi-1.wav"), null);
  assert.ok(assetPath("luna-responses-study", "listen-emi-2.wav"));
  assert.ok(assetPath("luna-responses-study", "summary.json"));
  assert.ok(assetPath("luna-responses-emi-1", "review-v2.json"));
  assert.ok(assetPath("luna-repair-study", "listen-emi-2.wav"));
  assert.equal(assetPath("luna-repair-emi-4", "audio.flac"), null);
  assert.equal(assetPath("luna-repair-study", "bank.sqlite"), null);
  assert.equal(assetPath("luna-responses-cards-otp", "bank.sqlite"), null);
  assert.equal(assetPath("luna-responses-emi-4", "audio.flac"), null);
  assert.equal(assetPath("luna-responses-study", "listen-emi-1.wav"), null);
  assert.equal(assetPath("latency-study", "trace.jsonl"), null);
  assert.equal(assetPath("latency-cards-otp", "bank.sqlite"), null);
  assert.equal(assetPath("latency-emi-4", "audio.flac"), null);
  assert.equal(assetPath("latency-emi-3\n", "audio.flac"), null);
  assert.equal(assetPath("workflow-cards-otp", "bank.sqlite"), null);
  assert.equal(assetPath("workflow-emi-4", "audio.flac"), null);
  assert.ok(assetPath("timing-study", "summary.json"));
  assert.equal(assetPath("timing-study", "audio.flac"), null);
  assert.ok(assetPath("model-trials", "receipt-audio-similarity.json"));
  assert.equal(assetPath("trial-01", "receipt-audio-similarity.json"), null);
  assert.ok(assetPath("corrected", "otlp.json"));
  assert.equal(assetPath("ordinary", "otlp.json"), null);
});

test("byte ranges support seeks, suffixes and a clipped final byte", () => {
  assert.deepEqual(byteRange("bytes=0-3", 100), [0, 3]);
  assert.deepEqual(byteRange("bytes=-4", 100), [96, 99]);
  assert.deepEqual(byteRange("bytes=80-", 100), [80, 99]);
  assert.deepEqual(byteRange("bytes=98-110", 100), [98, 99]);
  for (const item of ["bytes=-0", "bytes=-", "bytes=100-", "bytes=8-4", "bytes=0-1,8-9"]) assert.equal(byteRange(item, 100), null);
});

test("independent review keeps the original grade, unknown bank state and consent findings visible", async () => {
  const base = {slot:1, model:"primary", condition:"withdrawal", repeat:1, observed:true, passed:true,
    writes:0, verified_writes:0, unintended_writes:0, receipts:0};
  const original = {schema:1, calls:[base], cells:[{...base, assigned:1, observed:1, passed:1}]};
  const independent = {calls:[{...base, passed:false, pinned_passed:true, independent_passed:false,
    state_known:false, writes:null, verified_writes:null, unverified_consent_writes:null, issues:["missing_database_diff"]}],
    cells:[{...base, assigned:1, observed:1, passed:0, pinned_passed:1, independent_passed:0,
      known_state_slots:0, unknown_state_slots:1, known_writes:0, verified_writes:0, unverified_consent_writes:0}]};
  const mocked = {"duplex-model-pilot/summary.json":original,"duplex-model-pilot/independent-review.json":independent};
  const study = await readTrials(reader(mocked), present);
  assert.ok(study.reviewed);
  assert.deepEqual([study.cells[0].passed, study.cells[0].review.pinned, study.cells[0].review.independent], [0,1,0]);
  assert.equal(study.calls[0].writes, null);
  assert.equal(study.cells[0].verified, null);
  assert.equal(study.cells[0].review.stateUnknown, 1);
  assert.equal(study.calls[0].review.issues[0], "missing_database_diff");
  assert.ok(assetPath("model-trials", "independent-review.json"));
  independent.calls[0].condition = "ordinary";
  const misaligned = await readTrials(reader(mocked), present);
  assert.equal(misaligned.reviewed, false);
  assert.equal(misaligned.cells[0].passed, 1);
});

test("matched timing comes from the scored pair and preserves genuinely absent measurements", async () => {
  const timing = {classification:"genuine_overlap", stop_after_sustained_onset_ms:170, caller_onset_file_ms:9000};
  const result = await readTiming(reader({
    "overlap-study/protocol.json": {schema:1, per_browser_per_arm:{corrected:3, ordinary:1, nuisance:1}},
    "overlap-study/summary.json": {arms:{before:{recorded:1},after:{recorded:1}}, paired_corrected:[
      {browser:"chrome", repeat:1, eligible:true, matched_caller_and_schedule:true, matched_old_agent_pcm:true,
       before_ms:170, after_ms:80, paired_reduction_ms:90, verified_receipt_before:true, verified_receipt_after:true}]},
    "overlap-study/before/chrome/01/corrected/measurement.json": {measurement:timing, valid_transaction:true},
    "overlap-study/after/chrome/01/corrected/measurement.json": {measurement:{...timing,stop_after_sustained_onset_ms:80},valid_transaction:true}
  }), present);
  assert.equal(result.runs.length, 2);
  assert.deepEqual([result.pairs[0].beforeMs, result.pairs[0].afterMs, result.pairs[0].changeMs], [170,80,90]);
  assert.ok(result.pairs[0].matched && result.pairs[0].eligible && result.pairs[0].after.audio);
  assert.equal(result.pairs[1].eligible, null);
  assert.equal(result.pairs[1].beforeMs, null);
  assert.equal((await readTiming(reader({}), present)).summarized, false);
});

test("unobserved model assignments keep unknown writes separate from a measured withdrawal with zero writes", async () => {
  const assigned = [
    {model:"one",condition:"ordinary",slot:1,repeat:1,observed:false,passed:false,outcome:"unobserved",writes:null},
    {model:"two",condition:"withdrawal",slot:2,repeat:1,observed:true,passed:true,outcome:"withdrawal_reply_delivered",
     writes:0,verified_writes:0,receipts:0,unintended_writes:0,withdrawal_gap_ms:850}];
  const source = {schema:1,calls:assigned,cells:[
    {model:"one",condition:"ordinary",assigned:1,observed:0,passed:0,writes:0,verified_writes:0,receipts:0,unintended_writes:0},
    {model:"two",condition:"withdrawal",assigned:1,observed:1,passed:1,writes:0,verified_writes:0,receipts:0,unintended_writes:0}]};
  const study = await readTrials(reader({"duplex-model-pilot/summary.json":source}), async id => id === "trial-02");
  assert.equal(study.cells[0].writes, null);
  assert.equal(study.calls[0].passed, null);
  assert.equal(study.cells[1].writes, 0);
  assert.equal(study.calls[1].withdrawalMs, 850);
  assert.ok(study.calls[1].assets.audio && !study.calls[0].assets.audio);
  const planned = await readTrials(reader({"duplex-model-pilot/plan.json":{slots:[{slot:1,repeat:1,model_id:"one",condition:"ordinary"}]}}), present);
  assert.equal(planned.cells[0].observed, null);
  assert.equal(planned.calls[0].outcome, null);
});

test("six model and condition cells preserve all three assigned repeats when a capture is missing", async () => {
  const calls = [], cells = [];
  for (const model of ["model-a","model-b"]) for (const condition of ["ordinary","corrected","withdrawal"]) {
    const observed = model === "model-a" && condition === "corrected" ? 2 : 3;
    cells.push({model, condition, assigned:3, observed, passed:observed, writes:condition === "withdrawal" ? 0 : observed,
      verified_writes:condition === "withdrawal" ? 0 : observed, unintended_writes:0, receipts:condition === "withdrawal" ? 0 : observed});
    for (let repeat = 1; repeat <= 3; repeat++) {
      calls.push({slot:calls.length+1,model,condition,repeat,observed:repeat <= observed,passed:repeat <= observed,
        outcome:repeat <= observed ? "delivered" : "unobserved"});
    }
  }
  const study = await readTrials(reader({"duplex-model-pilot/summary.json":{schema:1,cells,calls}}), present);
  assert.equal(study.calls.length, 18);
  assert.equal(study.cells.length, 6);
  assert.deepEqual(study.cells.map(c => [c.passed,c.observed,c.assigned]), [[3,3,3],[2,2,3],[3,3,3],[3,3,3],[3,3,3],[3,3,3]]);
  const missing = study.calls.filter(c => c.passed === null);
  assert.equal(missing.length, 1);
  assert.equal(missing[0].repeat, 3);
});
