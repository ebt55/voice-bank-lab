"""Preserve the credential-overlap attempt and requeue its one normal infrastructure retry."""

import argparse
from contextlib import closing
from datetime import datetime, timezone
from hashlib import sha256
import json
from pathlib import Path
import shutil
import sqlite3

from runner.budget import atomic_lines
from runner.journal import run_lock


REASON = 'credential_rotation_during_call'


def _utc(timestamp):
    return datetime.fromtimestamp(timestamp, timezone.utc).isoformat()


def _preserve(path, row):
    if path.exists():
        if json.loads(path.read_text(encoding='utf-8')) != row:
            raise ValueError('Earlier infrastructure evidence differs from the saved attempt')
    else:
        atomic_lines(path, [row])


def queue_retry(root, call_id, rotated_utc):
    directory = root / 'results/local/calibration-v2/recheck-audio'
    time = datetime.fromisoformat(rotated_utc.replace('Z', '+00:00'))
    if time.tzinfo is None:
        raise ValueError('An observed timezone-aware rotation time is required')
    with run_lock(directory), closing(sqlite3.connect(directory / '.run.sqlite')) as db:
        run, config = db.execute('SELECT id,config FROM run').fetchone()
        config = json.loads(config)
        if (config.get('calibration_stage') != 'recheck-audio' or config.get('purpose') != 'prefreeze_calibration'
                or config.get('origin') != 'synthetic'):
            raise ValueError('Expected the repaired synthetic calibration journal')
        prefix, ordinal = call_id.rsplit('-', 1)
        if run != prefix or not ordinal.isdecimal():
            raise ValueError('Call ID is outside this calibration batch')
        job = int(ordinal) - 1
        archive = directory / 'infrastructure-replay' / call_id
        old = db.execute('SELECT reason FROM faults WHERE id=? AND attempt=1', (job,)).fetchone()
        if old == (REASON,):
            return json.loads((archive/'rotation.json').read_text(encoding='utf-8'))
        if old or db.execute("SELECT count(*) FROM jobs WHERE state!='done'").fetchone()[0]:
            raise ValueError('Finish the original cohort and inspect its first-attempt faults before retrying')
        saved = db.execute('SELECT state,attempt,record FROM jobs WHERE id=?', (job,)).fetchone()
        if not saved or saved[:2] != ('done', 1):
            raise ValueError('Only a first terminal attempt may take this retry')
        record = json.loads(saved[2]); relative = Path(record.get('audio_path', ''))
        if (record.get('call_id') != call_id or record.get('condition') != 'clean'
                or relative != Path('audio') / (call_id + '.wav')):
            raise ValueError('The retained calibration waveform must belong to this attempt')
        source = directory / relative
        finish = source.stat().st_mtime
        begin = finish - record['wall_seconds']
        if not begin + 1 < time.timestamp() < finish - 1:
            raise ValueError('The credential timestamp must be inside the observed call interval')
        dest = archive / relative
        dest.parent.mkdir(parents=True, exist_ok=True)
        audio_hash = sha256(source.read_bytes()).hexdigest()
        if not dest.exists():
            shutil.copy2(source, dest)
        if sha256(dest.read_bytes()).hexdigest() != audio_hash:
            raise ValueError('Could not preserve the first-attempt waveform exactly')
        event = {'call_id':call_id, 'first_attempt':1, 'retry_attempt':2, 'reason':REASON,
                 'credential_file_change_utc':time.isoformat(), 'estimated_start_utc':_utc(begin),
                 'waveform_completed_utc':_utc(finish), 'measured_wall_seconds':record['wall_seconds'],
                 'waveform_sha256':audio_hash, 'original_grade':record.get('grade', {}).get('passed')}
        _preserve(archive/'calls.jsonl', record)
        _preserve(archive/'rotation.json', event)
        with db:
            db.execute('INSERT INTO faults(id,attempt,reason) VALUES(?,1,?)', (job,REASON))
            db.execute("UPDATE jobs SET state='retry',record=NULL,receipt=NULL WHERE id=?", (job,))
        return event


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--root', type=Path, default=Path.cwd())
    parser.add_argument('--call-id', required=True)
    parser.add_argument('--rotated-utc', required=True)
    args = parser.parse_args()
    print(json.dumps(queue_retry(args.root.resolve(), args.call_id, args.rotated_utc)))
