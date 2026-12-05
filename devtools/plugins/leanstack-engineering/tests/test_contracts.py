"""Exercise collection, receiver handling, redacted defaults and failed coverage."""

import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path


TOOL = Path(__file__).resolve().parents[1] / "scripts" / "contracts.py"


def check(source: str) -> subprocess.CompletedProcess[str]:
    """Run the checker on a temporary extensionless script and return its output."""
    with tempfile.TemporaryDirectory() as folder:
        path = Path(folder) / "entry"
        path.write_text(source, encoding="utf-8")
        return subprocess.run([sys.executable, "-B", str(TOOL), "--check", str(path)],
                              capture_output=True, text=True, timeout=10, check=False)


class ContractTests(unittest.TestCase):
    """Verify that missing coverage cannot look like a successful check."""

    def test_methods_and_nested_functions(self) -> None:
        """Recognize async methods, parameter kinds and a nested function."""
        result = check("""
class Writer:
    # Why: Preserve message order.
    # Args: number is the sequence number and key selects the queue.
    # How: Delegate queue accounting to the nested counter.
    # Returns: None.
    @classmethod
    async def send(cls, number: int, /, *, key: str = 'example-default') -> None:
        '''Send one numbered message.'''
        def update(*items: int, **labels: str) -> int:
            '''Return the item count.
            Why: The queue needs the batch size.
            Args: items contains the batch and labels contains routing tags.
            How: Read the tuple length.
            Returns: Number of items in the batch.
            '''
            return len(items)
""")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertNotIn("example-default", result.stdout)
        rows = [json.loads(line) for line in result.stdout.splitlines()]
        self.assertEqual(rows[0]["signature"], "async Writer.send(cls, number: int, /, *, key: str = ...) -> None")
        self.assertEqual(rows[1]["symbol"], "Writer.send.update")

    def test_missing_contract(self) -> None:
        """Detect a missing static parameter annotation, result and docstring."""
        result = check("class C:\n @staticmethod\n def f(self): pass\n")
        self.assertEqual(result.returncode, 1)
        self.assertEqual(json.loads(result.stdout)["missing"], ["parameter:self", "return", "doc"])

    def test_doc_fields_and_parameter_names(self):
        source = """# Report a tenant's limit.
# Why: Admission needs an upper bound.
# Args: count is the current allocation.
# How: Subtract the allocation from capacity.
# Returns: Remaining slots.
def slots(count: int, capacity: int) -> int:
    return capacity - count
"""
        row = json.loads(check(source).stdout)
        self.assertEqual(row["missing"], ["doc:arg:capacity"])
        self.assertEqual(row["start"], 1)
        self.assertEqual(check(source.replace("the current allocation", "allocated slots and capacity is the cap")).returncode, 0)
        for key in ("Why", "Args", "How", "Returns"):
            bad = check(source.replace(key + ":", key + " missing"))
            self.assertIn("doc:" + key, json.loads(bad.stdout)["missing"])

    def test_empty_and_invalid(self) -> None:
        """Distinguish an empty selection from invalid Python syntax."""
        self.assertEqual(check("VALUE = 2\n").returncode, 1)
        self.assertEqual(check("def broken(\n").returncode, 2)
