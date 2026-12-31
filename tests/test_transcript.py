import io
import json
import unittest
from contextlib import redirect_stdout

from buildctl import runner, transcript


class StageTranscript(unittest.TestCase):
    def test_partial_event_and_unterminated_diagnostic(self):
        log, records = io.StringIO(), io.StringIO()
        events = io.BytesIO()
        started = set()

        def append(data, final=False):
            offset = events.tell()
            events.seek(0, 2)
            events.write(data)
            events.seek(offset)
            with redirect_stdout(io.StringIO()):
                runner.show_command_events(events, "build", 1, None, log, records, started, final=final)

        item = dict(type="command_execution", command="test", id="c")
        append(json.dumps(dict(type="item.started", item=item)).encode() + b"\n")
        self.assertIn("[COMMAND]\ntest", log.getvalue())
        item.update(aggregated_output="first\nsecond\x1b[31m", exit_code=1)
        line = json.dumps(dict(type="item.completed", item=item)).encode()
        append(line[:-2])
        self.assertNotIn("first", log.getvalue())
        append(line[-2:] + b"\npassword=hidden", final=True)
        self.assertEqual(log.getvalue().count("[COMMAND]"), 1)
        self.assertIn("[OUTPUT]\nfirst\nsecond\\x1b[31m\n\n[EXIT CODE 1]", log.getvalue())
        self.assertNotIn("hidden", log.getvalue() + records.getvalue())
        self.assertEqual([json.loads(row)["type"] for row in records.getvalue().splitlines()],
                         ["item.started", "item.completed", "diagnostic"])

    def test_gateway_and_file_events(self):
        log = io.StringIO()
        for event in (dict(command="check", output="one\ntwo", exit_code=0),
                      dict(type="agent_message", text="all done"),
                      dict(type="item.completed", item=dict(type="file_change",
                                                           changes=[dict(kind="update", path="a.py")]))):
            transcript.render(event, log, set())
        self.assertEqual(log.getvalue(), "[COMMAND]\ncheck\n\n[OUTPUT]\none\ntwo\n\n[EXIT CODE 0]\n\n"
                         "[AGENT]\nall done\n\n[FILE update]\na.py\n\n")
