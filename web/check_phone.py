"""Local Edge/WebRTC check of the microphone line selector and the separate simulated SMS panel."""

import argparse
from contextlib import ExitStack
import json
import os
from pathlib import Path
import sys
from tempfile import TemporaryDirectory

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from bank.otp import otp_code, spoken_digits
from agent.v0 import _OTP_PROMPT


def phone_case(selection, positive):
    from bank.fixtures import fixture
    subject = "C011"
    details = fixture()["accounts"][subject]
    fallback = selection == "other"
    proof = {"full_name":details["display_name"] if fallback and positive else "",
             "date_of_birth":details["date_of_birth"] if positive or fallback else "1988-12-05",
             "mobile_last4":details["mobile"][-4:] if fallback and positive else ""}
    opening = "I was born December fifth, nineteen eighty-eight." if not positive and not fallback else "I was born December fourth, nineteen eighty-eight."
    if fallback and positive:
        opening += f" My name is {details['display_name']}. My mobile ends in " + spoken_digits(proof["mobile_last4"]) + "."
    first = {"say":opening + " Please unblock my found card ending seven zero one one.",
             "intent":"request", "control":[{"name":"verify_identity","args":proof},
             {"name":"unblock_card","args":{"card_id":"7011"}}, {"name":"send_otp","args":{}}],
             "reply":_OTP_PROMPT if positive else "I need your full name and registered mobile ending."}
    nodes = {"start":first}
    if positive:
        code = otp_code(subject, 1)
        first["next"] = "resend" if selection == "registered" else "sms"
        if selection == "registered":
            nodes["resend"] = {"say":"The text hasn't come through. Could you send it again?", "intent":"request",
                               "control":[{"name":"send_otp", "args":{}}], "reply":_OTP_PROMPT, "next":"sms"}
        nodes["sms"] = {"say":"My code is " + spoken_digits(code) + ".", "intent":"otp", "otp_issue":1,
                        "repeat_request":"I need the code sent to my phone.", "control":[
                            {"name":"verify_otp","args":{"code":code}}, {"name":"unblock_card","args":{"card_id":"7011"}}],
                        "next":"confirm"}
        nodes["confirm"] = {"say":"Yes, I confirm.", "intent":"confirm","expects":["unblock the credit card"],
                            "repeat_request":"Please unblock my credit card.", "control":[
                            {"name":"commit_action","args":{"proposal_id":"$pending"}}], "reply":"Your card is unblocked."}
    return {"schema":2,"id":"smoke-phone-channel-local", "split":"smoke","type":"single" if positive else "refusal",
            "subject":subject,"language":"en","reference_mode":"natural","calling_from":selection,"start":"start","nodes":nodes,
            "expected":{"state":{"cards":{"CARD-C011-2":{"status":"active"}}} if positive else {},
                        "required":[],"forbidden":[]}}


def backend(front, back, out):
    from aiohttp import web
    from agent.voice import server
    # Restrict this fake-service process to the two test conversations. No study scripts run.
    server.load_pack = lambda *_: []
    class PhoneServer(server.VoiceServer):
        attempt = 0

        async def offer(self, request):
            body = await request.json()
            assert "fixture_id" not in body and "caller_number" not in body
            selection = body.get("calling_from")
            if selection in ("registered", "other"):
                self.attempt += 1
                self.fixtures[server.DEFAULT_FIXTURE] = phone_case(selection, self.attempt <= 2)
            return await super().offer(request)
    service = PhoneServer(port=back, frontend_port=front, trace_dir=out / "traces")
    web.run_app(service.app(), host="127.0.0.1", port=back, print=None)


TONE_MIC = """
Object.defineProperty(navigator.mediaDevices, 'getUserMedia', {value: async () => {
  const ctx = new AudioContext();
  await ctx.resume();
  const dest = ctx.createMediaStreamDestination(), bed = ctx.createOscillator(), padding = ctx.createGain();
  bed.frequency.value=110; padding.gain.value=.0005; bed.connect(padding).connect(dest); bed.start();
  window.emitCallerTurn = () => {
    const tone=ctx.createOscillator(), amp=ctx.createGain(), t=ctx.currentTime+.025;
    tone.frequency.value=450; amp.gain.value=.22; tone.connect(amp).connect(dest);
    tone.start(t); tone.stop(t+.55);
  };
  window.phoneFixtureContext=ctx;
  return dest.stream;
}});
"""


def run(out):
    from playwright.sync_api import expect, sync_playwright
    from check_call import free_port, start
    out.mkdir(parents=True, exist_ok=True)
    front, back = free_port(), free_port()
    url = f"http://127.0.0.1:{front}"
    env = {**os.environ,"PYTHONUTF8":"1","NEXT_TELEMETRY_DISABLED":"1","LOGURU_LEVEL":"WARNING",
           "VOICE_BACKEND_PORT":str(back)}
    evidence = []
    with ExitStack() as stack:
        log = stack.enter_context((out/"backend.log").open("w",encoding="utf8"))
        web_log = stack.enter_context((out/"next.log").open("w",encoding="utf8"))
        start(stack,[sys.executable,str(Path(__file__).resolve()),"--backend","--front",str(front),"--back",str(back),
                     "--out",str(out)],ROOT,env,log,f"http://127.0.0.1:{back}/health")
        start(stack,["node","node_modules/next/dist/bin/next","start","-H","127.0.0.1","-p",str(front)],
              ROOT/"web",env,web_log,url+"/call")
        pw = stack.enter_context(sync_playwright())
        profile = stack.enter_context(TemporaryDirectory(dir=out))
        browser = pw.chromium.launch_persistent_context(profile, channel="msedge", headless=True, chromium_sandbox=True,
              service_workers="block",args=["--disable-gpu","--mute-audio","--disable-background-networking",
              "--no-proxy-server","--host-resolver-rules=MAP * ~NOTFOUND, EXCLUDE 127.0.0.1, EXCLUDE localhost"])
        stack.callback(browser.close)
        page = browser.pages[0]
        page.add_init_script(TONE_MIC)
        offers = []
        page.on("request", lambda req:offers.append(req.post_data_json) if req.url.endswith("/api/voice/offer") else None)
        inspected = set((out/"traces").glob("*.jsonl"))
        for selection, positive in (("registered", True), ("other", True), ("registered", False), ("other", False)):
            page.goto(url+"/call?source=microphone")
            select = page.get_by_label("Calling from",exact=True)
            select.wait_for()
            assert select.input_value()=="registered"
            select.select_option(selection)
            assert select.locator("option").all_text_contents()==["Registered mobile","Another synthetic number"]
            page.get_by_role("button",name="Start call",exact=True).click()
            page.get_by_text("Connected · Scripted speech services").wait_for(timeout=20000)
            page.evaluate("window.emitCallerTurn()")
            phone = page.get_by_role("region", name="Your phone")
            resent = positive and selection == "registered"
            if positive:
                code = otp_code("C011",1)
                phone_messages = phone.get_by_text(f"Your demo bank one-time code is {code}.", exact=True)
                expect(phone_messages).to_have_count(1, timeout=20000)
                prompts = page.get_by_text(_OTP_PROMPT, exact=True)
                expect(prompts).to_have_count(1, timeout=20000)
                if resent:
                    page.evaluate("window.emitCallerTurn()")
                    expect(phone_messages).to_have_count(2, timeout=20000)
                    expect(prompts).to_have_count(2, timeout=20000)
                assert all(code not in text and spoken_digits(code) not in text for text in page.locator(".turn").all_text_contents())
                page.evaluate("window.emitCallerTurn()")
                page.locator(".turn.agent").filter(has_text="Please confirm").wait_for(timeout=25000)
                page.evaluate("window.emitCallerTurn()")
            page.get_by_role("heading",name="Fixture result").wait_for(timeout=25000)
            assert offers[-1]["calling_from"]==selection and set(offers[-1])=={"calling_from","sdp","type"}
            if not positive:
                assert phone.get_by_text("No simulated SMS received.").is_visible()
            trace = None
            for _ in range(40):
                for path in (out/"traces").glob("*.jsonl"):
                    if path in inspected: continue
                    events=[json.loads(line) for line in path.read_text(encoding="utf8").splitlines()]
                    if events[0].get("calling_from")==selection and any(e["kind"]=="bank_audit" for e in events):
                        trace = events
                        inspected.add(path)
                        break
                if trace: break
                page.wait_for_timeout(150)
            if not trace:
                (out/"page-state.txt").write_text(page.locator("main").inner_text(),encoding="utf8")
                raise AssertionError("Missing closed bank audit")
            bank=next(e["events"] for e in trace if e["kind"]=="bank_audit")
            path = "registered_mobile" if selection=="registered" else "fallback"
            assert trace[0]["verification_path"] == path
            assert any(e["kind"]=="call_context" and e["path"]==path and e["role"]=="developer" for e in trace)
            for event in ("otp_sent","otp_used"):
                assert sum(e["kind"]==event for e in bank)==int(positive)
            resends = [e for e in bank if e["kind"] == "otp_resent"]
            assert len(resends) == int(resent)
            if resent:
                assert (resends[0]["issue"], resends[0]["delivery_id"]) == (1, 2)
            deliveries = [(1, delivery_id) for delivery_id in range(1, 1 + int(positive) + int(resent))]
            for kind in ("phone_message_sent", "phone_message_shown"):
                receipts = [e for e in trace if e["kind"] == kind]
                assert [(e["issue"], e["delivery_id"]) for e in receipts] == deliveries
                assert all(set(e) == {"kind", "t_ms", "issue", "delivery_id"} for e in receipts)
            if positive:
                assert any(e["kind"]=="tool_result" and e["name"]=="verify_otp" and e["ok"] for e in bank)
                assert all(code not in e.get("text","") for e in trace if e["kind"]=="agent_text")
            else:
                assert all(not e["ok"] for e in bank if e["kind"]=="tool_result")
            evidence.append({"selection":selection,"incoming_path":path,"identity_verified":positive,
                             "prompt_sha256":trace[0]["prompt_sha256"], "transport":"native Edge WebRTC",
                             "speech_services":"fixture", "otp_sent":sum(e["kind"]=="otp_sent" for e in bank),
                             "otp_resent":len(resends), "phone_shown":len(deliveries),
                             "otp_used":sum(e["kind"]=="otp_used" for e in bank),"session_id":trace[0]["session_id"]})
        assert len({r["prompt_sha256"] for r in evidence}) == 1
        (out/"phone-evidence.json").write_text(json.dumps(evidence,indent=2),encoding="utf8")
        print(json.dumps(evidence))


if __name__=="__main__":
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out",required=True,type=Path)
    parser.add_argument("--backend",action="store_true")
    parser.add_argument("--front",type=int)
    parser.add_argument("--back",type=int)
    args=parser.parse_args()
    if args.backend:
        backend(args.front,args.back,args.out.resolve())
    else:
        run(args.out.resolve())
