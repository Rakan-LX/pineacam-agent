"""Independent tests of the restricted JSON computation worker."""

import json
from pathlib import Path
import subprocess
import sys
from time import monotonic
import unittest
from unittest.mock import patch

from evolution import sandbox


_NORMAL = """def transform(data):
    counts = {}
    for label in data["labels"]:
        counts[label] = counts.get(label, 0) + 1
    return counts
"""


class SandboxAcceptanceTest(unittest.TestCase):
    def test_worker_uses_isolated_python_no_environment_and_no_other_fd(self):
        with patch.object(sandbox.subprocess, "run", wraps=subprocess.run) as spawn:
            sandbox.validate(_NORMAL)

        spawn.assert_called_once()
        args, kwargs = spawn.call_args
        command = args[0]
        self.assertEqual(Path(command[0]).resolve(), Path(sys.executable).resolve())
        self.assertEqual(command[1:4], ["-I", "-S", "-B"])
        self.assertEqual(Path(command[4]).resolve(), Path(sandbox.__file__).resolve())
        self.assertEqual(kwargs["env"], {})
        self.assertEqual(kwargs["stderr"], subprocess.DEVNULL)
        self.assertTrue(kwargs["close_fds"])
        self.assertGreater(kwargs["timeout"], 0)
        self.assertLessEqual(kwargs["timeout"], 5)
        if sys.platform == "linux":
            self.assertTrue(kwargs["start_new_session"])
        self.assertEqual(json.loads(kwargs["input"]), [_NORMAL, None])

    def test_policy_refuses_unsupported_syntax_and_effects(self):
        examples = {
            "module_import": "    import math\n    return 1",
            "process_output": "    print(data)\n    return 1",
            "arbitrary_method": "    return data.clear()",
            "unbounded_control_flow": "    while False:\n        pass\n    return 1",
            "unsupported_function_definition": "    def inner():\n        return 1\n    return 1",
        }
        for label, body in examples.items():
            source = f"def transform(data):\n{body}\n"
            with self.subTest(label=label), self.assertRaises(sandbox.SandboxError) as raised:
                sandbox.validate(source)
            self.assertNotIsInstance(raised.exception, sandbox.SandboxUnavailable)

    @unittest.skipIf(sys.platform == "linux", "Linux runs the isolated worker")
    def test_execution_fails_closed_without_supported_limits(self):
        with self.assertRaises(sandbox.SandboxUnavailable):
            sandbox.run(_NORMAL, {"labels": ["oak"]})

    @unittest.skipUnless(sys.platform == "linux", "requires the Linux execution backend")
    def test_pure_result_depends_only_on_current_json_input(self):
        entries = {"labels": ["birch", "oak", "birch"]}
        self.assertEqual(sandbox.run(_NORMAL, entries), {"birch": 2, "oak": 1})
        self.assertEqual(entries, {"labels": ["birch", "oak", "birch"]})
        self.assertEqual(sandbox.run(_NORMAL, {"labels": []}), {})
        self.assertEqual(sandbox.run(_NORMAL, {"labels": ["樟", "樟", "槐"]}), {"樟": 2, "槐": 1})

    @unittest.skipUnless(sys.platform == "linux", "requires the Linux execution backend")
    def test_computation_and_data_budgets_reject_cleanly(self):
        excessive_steps = """def transform(data):
    total = 0
    for first in range(256):
        for second in range(256):
            total = total + first + second
    return total
"""
        large_result = 'def transform(data):\n    return "a" * 20000\n'
        tests = (
            (excessive_steps, None),
            (large_result, None),
            (_NORMAL, {"labels": ["oak"] * 5000}),
            (_NORMAL, {"labels": [float("inf")]}),
        )
        for index, (source, data) in enumerate(tests):
            with self.subTest(case=index):
                started = monotonic()
                with self.assertRaises(sandbox.SandboxError) as raised:
                    sandbox.run(source, data)
                self.assertNotIsInstance(raised.exception, sandbox.SandboxUnavailable)
                self.assertLess(monotonic() - started, 6)
        self.assertEqual(sandbox.run(_NORMAL, {"labels": ["maple"]}), {"maple": 1})


if __name__ == "__main__":
    unittest.main()
