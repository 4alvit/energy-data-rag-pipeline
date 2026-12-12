"""Regression coverage for selecting the attempt-scoped native upload names."""

import importlib.util
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
SPEC = importlib.util.spec_from_file_location(
    "native_containers", ROOT / "scripts/native_containers.py"
)
native = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(native)

CELLS = [f"{product}-{arch}" for product in native.PRODUCTS for arch in native.ARCHITECTURES]
RUN = 48879595042


def upload(root: Path, name: str, payload: str) -> None:
    directory = root / name
    directory.mkdir()
    (directory / "cell.txt").write_text(payload)


class AttemptScopedUploadTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.inputs = Path(self.temporary.name) / "native-attempts"
        self.inputs.mkdir()
        self.output = Path(self.temporary.name) / "native-inputs"

    def attempt_scoped(self, cell: str, attempt: int) -> str:
        return f"native-cell-{cell}-attempt-{attempt}-run-{RUN}-attempt-{attempt}"

    def test_attempt_scoped_names_select_the_newest_upload_of_each_cell(self):
        for cell in CELLS:
            upload(self.inputs, self.attempt_scoped(cell, 1), f"{cell}@1")
        for cell in CELLS[: len(native.PRODUCTS)]:
            upload(self.inputs, self.attempt_scoped(cell, 2), f"{cell}@2")
        selected = native.select(self.inputs, self.output)
        expected = {cell: 2 if cell in CELLS[: len(native.PRODUCTS)] else 1 for cell in CELLS}
        self.assertEqual(expected, selected)
        for cell, attempt in expected.items():
            self.assertEqual(f"{cell}@{attempt}", (self.output / cell / "cell.txt").read_text())

    def test_legacy_attempt_names_still_select(self):
        for cell in CELLS:
            upload(self.inputs, f"native-cell-{cell}-attempt-1", f"{cell}@1")
        self.assertEqual({cell: 1 for cell in CELLS}, native.select(self.inputs, self.output))

    def test_attempt_scoped_name_must_repeat_the_same_run_attempt(self):
        for cell in CELLS:
            upload(self.inputs, self.attempt_scoped(cell, 1), f"{cell}@1")
        upload(
            self.inputs,
            f"native-cell-{CELLS[0]}-attempt-1-run-{RUN}-attempt-2",
            f"{CELLS[0]}@2",
        )
        with self.assertRaises(ValueError):
            native.select(self.inputs, self.output)

    def test_unexpected_upload_name_is_rejected(self):
        for cell in CELLS:
            upload(self.inputs, self.attempt_scoped(cell, 1), f"{cell}@1")
        upload(self.inputs, f"native-cell-{CELLS[0]}-attempt-1-run-{RUN}", f"{CELLS[0]}@1")
        with self.assertRaises(ValueError):
            native.select(self.inputs, self.output)


if __name__ == "__main__":
    unittest.main()
