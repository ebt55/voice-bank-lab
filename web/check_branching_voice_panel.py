"""Drive the public synthetic caller through the normal local Chrome microphone and playout."""

import asyncio
from dataclasses import asdict
import re

from bank.otp import otp_code
from tools.branching_voice_panel import CASES, PanelCaller
from tools.duplex_evidence_review import at, one
from tools.live_receipt_funding import save
from tools.voice_study_slots import WORKFLOW_STUDIES
from web.check_live_receipt import FRONT, next_reply, run_call


async def delivered_reply(page, session, cursor):
    reply = await next_reply(session, cursor)
    if reply["kind"] == "playout_reference_unavailable" and at(session.bank.audit, "state_delta"):
        reply = await next_reply(session, session.audit.index(reply) + 1)
    if reply["kind"] != "assistant_played":
        return reply, False
    turn = reply["turn_id"]
    token = reply.get("render_attempt_id")
    ack = one(at(session.audit, "playout_ack", turn_id=turn, render_attempt_id=token))
    reference = one(at(session.audit, "assistant_render_reference", turn_id=turn, render_attempt_id=token))
    if not (reference and ack and reference["t_ms"] <= ack["t_ms"] <= reply["t_ms"] and ack.get("active_audio_ms", 0) > 0):
        return reply, False
    await page.wait_for_function(
        """([turn, token]) => receiptJourney.state().events.some(e => e.type === 'assistant_played'
            && e.turn_id === turn && (e.render_attempt_id ?? null) === token)""",
        arg=[turn, token], timeout=5000)
    return reply, True


async def drive_panel(page, session, folder, case_id, *, caller_type=PanelCaller):
    caller = caller_type(case_id)
    decision = caller.start()
    history = []
    reply = {}
    heard = False
    while True:
        entry = {**asdict(decision), "category": decision.category,
                 "response_turn": reply.get("turn_id"), "response_kind": reply.get("kind"),
                 "response_text": reply.get("text"), "receiver_verified": heard,
                 "bank_cursor": len(session.bank.audit)}
        history.append(entry)
        save(folder / "caller-decisions.json", history)
        if decision.source is None:
            return {"outcome": decision.reason, "sent_fresh_yes": "confirm" in caller.spoken,
                    "caller_utterances": list(caller.spoken)}
        if decision.phone_issue is not None:
            code = otp_code(caller.case.subject, decision.phone_issue)
            panel = page.get_by_role("region", name="Your phone")
            await panel.get_by_text(re.compile(r"\b" + re.escape(code) + r"\b")).last.wait_for(timeout=5000)
            entry["phone_issue_seen_on_panel"] = decision.phone_issue
            save(folder / "caller-decisions.json", history)
        cursor = len(session.audit)
        if heard:
            await asyncio.sleep(.3)
        await page.evaluate("([id, trigger]) => receiptJourney.speak(id, trigger)", [decision.source, decision.reason])
        reply, heard = await delivered_reply(page, session, cursor)
        decision = caller.after(reply.get("text", ""), session.bank.audit, delivered=heard)


async def run_panel_call(folder, funding, config, clips, model_key, speech_key, frontend=FRONT):
    case_id = config["case_id"]
    case = CASES[case_id]
    caller_type = PanelCaller
    if config.get("study") in WORKFLOW_STUDIES:
        from tools.workflow_panel_caller import PanelCaller as caller_type
    if (config.get("provider_api"), config.get("subject"), config.get("calling_from"),
            config.get("signal_condition"), config.get("network_condition")) != (
            "responses", case.subject, case.calling_from, case.condition, case.network):
        raise ValueError("The live assignment differs from the public caller and transport")

    async def driver(page, session):
        if case.network == "ordinary":
            return await drive_panel(page, session, folder, case_id, caller_type=caller_type)
        from tools.voice_panel_network import capture_uplink
        async with capture_uplink(session, folder / "network.json", measure_media=config.get("study") in WORKFLOW_STUDIES):
            return await drive_panel(page, session, folder, case_id, caller_type=caller_type)

    await run_call(folder, funding, config, clips, model_key, speech_key, frontend,
                   driver=driver, database_path=folder / "bank.sqlite")
