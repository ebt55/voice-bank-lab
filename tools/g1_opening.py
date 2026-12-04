"""Replay the registered caller's first sentence on the text agent under a calibration reservation."""
import argparse
from dataclasses import asdict
import json

from agent import Agent, OpenAIChatModel
from agent.model import MODEL_ID, reasoning_effort_for
from runner.__main__ import key_from_local, project_ledger
from runner.budget import MeteredModel, ceiling, require_prepaid
from runner.calibration import AREA, PILOT, ROOT, active_agent_code_sha256, active_prompt_sha256
from runner.calls import TracedBank, simulation_bank_options
from runner.journal import run_batch


QUESTION = "My debit card's gone missing. Could you block it?"


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--live', action='store_true')
    args = parser.parse_args()
    prompt = active_prompt_sha256()
    bound = ceiling(caps=PILOT, model_id=MODEL_ID)
    if not args.live:
        print(json.dumps({'caller': QUESTION, 'prompt_sha256': prompt, 'maximum_nusd': asdict(bound)}))
        return
    ledger = project_ledger(calibration=True)
    key = key_from_local('OPENAI_API_KEY')
    case = {'id':'g1-opening-cards', 'type':'diagnostic', 'split':'smoke', 'subject':'C001',
            'calling_from':'registered', 'caller':QUESTION}
    config = {'purpose':'prefreeze_opening_replay', 'model_id':MODEL_ID, 'prompt_sha256':prompt,
              'agent_code_sha256':active_agent_code_sha256(),
              'reasoning_effort':reasoning_effort_for(MODEL_ID), 'caps':asdict(PILOT)}

    def replay(scenario, meta):
        require_prepaid(ledger, meta, audio=False)
        bank = TracedBank(**simulation_bank_options(scenario))
        try:
            model = MeteredModel(OpenAIChatModel(api_key=key, model_id=MODEL_ID), PILOT)
            agent = Agent(model, bank)
            if agent.prompt_sha256 != prompt:
                raise ValueError('The prompt changed after reservation')
            reply = agent.respond(scenario['caller'])
            return {**meta, 'caller':scenario['caller'], 'reply':reply, 'model_events':agent.model_events,
                    'model_usage':model.measurements(), 'bank_events':bank.audit,
                    'termination':'completed'}, model.receipt()
        finally:
            bank.close()

    out = ROOT / AREA / 'opening-replay' / prompt
    run_batch(out, [(case, 'text', 1)], config, ledger, replay, lambda _: bound, workers=1)
    (row,) = [json.loads(line) for line in (out / 'calls.jsonl').read_text(encoding='utf8').splitlines()]
    print(json.dumps({k:row.get(k) for k in ('call_id', 'prompt_sha256', 'termination', 'reply')}))


if __name__ == '__main__':
    main()
