from contextlib import closing
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
import unittest

from tools.credential_retry import queue_retry


class RotationRetryTests(unittest.TestCase):
    def test_only_overlapping_terminal_first_attempt_is_preserved_and_retried_once(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            folder = root/"results/local/calibration-v2/recheck-audio"
            (folder/"audio").mkdir(parents=True)
            wav = folder/"audio/test-1.wav"
            wav.write_bytes(b"first-attempt waveform")
            second = 1700000000
            os.utime(wav, (second,second))
            utc = lambda moment: datetime.fromtimestamp(moment,timezone.utc).isoformat()
            record = {"call_id":"test-1","wall_seconds":20,"condition":"clean","audio_path":"audio/test-1.wav",
                      "grade":{"passed":True}}
            with closing(sqlite3.connect(folder/".run.sqlite")) as db:
                db.executescript("""
                    CREATE TABLE run(id TEXT, config TEXT);
                    CREATE TABLE jobs(id INTEGER, state TEXT, attempt INTEGER, record TEXT, receipt TEXT);
                    CREATE TABLE faults(id INTEGER, attempt INTEGER, reason TEXT);
                """)
                db.execute("INSERT INTO run VALUES('test',?)",(json.dumps({"calibration_stage":"recheck-audio",
                           "purpose":"prefreeze_calibration","origin":"synthetic"}),))
                db.execute("INSERT INTO jobs VALUES(0,'done',1,?,'{}')",(json.dumps(record),))
                db.execute("INSERT INTO jobs VALUES(1,'running',1,NULL,NULL)")
                db.commit()
                with self.assertRaises(ValueError):
                    queue_retry(root,"test-1",utc(second-10))
                db.execute("UPDATE jobs SET state='done' WHERE id=1")
                db.commit()
                with self.assertRaises(ValueError):
                    queue_retry(root,"test-1",utc(second+1))
                receipt = queue_retry(root,"test-1",utc(second-10))
                self.assertTrue(receipt["original_grade"])
                self.assertEqual(db.execute("SELECT state,attempt FROM jobs WHERE id=0").fetchone(), ("retry",1))
                self.assertEqual(json.loads((folder/"infrastructure-replay/test-1/calls.jsonl").read_text()),record)
                wav.write_bytes(b"second-attempt waveform")
                self.assertEqual(queue_retry(root,"test-1",utc(second-10)),receipt)
                self.assertEqual(db.execute("SELECT count(*) FROM faults").fetchone(),(1,))
                self.assertEqual((folder/"infrastructure-replay/test-1/audio/test-1.wav").read_bytes(),
                                 b"first-attempt waveform")
