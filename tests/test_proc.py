"""LineProcess: stdin input and the overall and idle timeouts."""

import sys
import time
import unittest

from crewdesk.adapters.proc import DEFAULT_IDLE_TIMEOUT, DEFAULT_TOTAL_TIMEOUT, LineProcess
from support import TempDirTestCase

ECHO_STDIN = "import sys; data = sys.stdin.buffer.read().decode('utf-8'); " \
             "sys.stdout.buffer.write(data.upper().encode('utf-8') + b'\\n')"
SILENT = "import time; print('start', flush=True); time.sleep(30)"
CHATTY = "import time\nfor i in range(600):\n    print(i, flush=True)\n    time.sleep(0.05)"


class LineProcessTests(TempDirTestCase):
    def run_py(self, code, **kwargs):
        proc = LineProcess([sys.executable, "-c", code], cwd=self.workdir, **kwargs)
        with proc:
            lines = list(proc.lines())
            if proc.timed_out is None:
                proc.finish()
        return proc, lines

    def test_input_text_goes_to_stdin(self):
        proc, lines = self.run_py(ECHO_STDIN, input_text="héllo ✓")
        self.assertEqual(lines, ["HÉLLO ✓"])
        self.assertIsNone(proc.timed_out)

    def test_idle_timeout(self):
        started = time.monotonic()
        proc, lines = self.run_py(SILENT, idle_timeout=1.0)
        self.assertEqual(lines, ["start"])
        self.assertEqual(proc.timed_out, "idle")
        self.assertTrue(proc.killed)
        self.assertLess(time.monotonic() - started, 20)
        self.assertIsNotNone(proc.returncode)

    def test_total_timeout_even_with_output(self):
        proc, lines = self.run_py(CHATTY, idle_timeout=5.0, total_timeout=1.5)
        self.assertEqual(proc.timed_out, "total")
        self.assertGreater(len(lines), 3)
        self.assertLess(len(lines), 600)

    def test_no_timeout_when_finished_in_time(self):
        proc, lines = self.run_py("print('a'); print('b')", idle_timeout=10, total_timeout=10)
        self.assertEqual(lines, ["a", "b"])
        self.assertIsNone(proc.timed_out)
        self.assertFalse(proc.killed)

    def test_defaults_are_set(self):
        self.assertEqual(DEFAULT_IDLE_TIMEOUT, 900.0)
        self.assertEqual(DEFAULT_TOTAL_TIMEOUT, 3600.0)


if __name__ == "__main__":
    unittest.main()
