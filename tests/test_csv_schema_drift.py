import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

from csv_schema_drift import ContractError, load_contract, valid, verify

ROOT = Path(__file__).resolve().parents[1]


class CheckTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name)
        self.contract = self.path / "contract.json"

    def fixture(self, rows, columns=None):
        if columns is None:
            columns = {"id": {"type": "integer"}, "note": {"type": "text"}}
        self.contract.write_text(json.dumps({"tables": {"sample": {
            "file": "sample.csv", "columns": columns, "primary_key": ["id"]
        }}}))
        target = self.path / "sample.csv"
        target.write_bytes(rows)
        return verify(load_contract(self.contract))

    def test_exact_header(self):
        issues = self.fixture(b'note,id\na,1\n')
        self.assertEqual([(i.code, i.line) for i in issues], [("header-order", 1)])

    def test_redacts_unknown_header(self):
        issues = self.fixture(b'id,SECRET-HEADER\n1,a\n')
        self.assertEqual({i.code for i in issues}, {"missing-column", "unexpected-column"})
        self.assertNotIn("SECRET", repr(issues))

    def test_duplicate_header(self):
        self.assertEqual({i.code for i in self.fixture(b'id,note,note\n1,a,b\n')},
                         {"duplicate-header"})

    def test_multiline_cells_preserve_physical_line(self):
        result = self.fixture(b'id,note\r\n1,"Line one\r\nLine two"\r\n1,Secret text\r\n')
        self.assertEqual([(i.code, i.line, i.detail) for i in result],
                         [("duplicate-key", 4, "first occurrence at line 2")])

    def test_invalid_utf8_is_redacted_and_has_no_guessed_line(self):
        issues = self.fixture(b'id,note\n1,SECRET\xff\n')
        self.assertEqual([(i.code, i.line) for i in issues], [("invalid-utf8", None)])
        self.assertNotIn("SECRET", repr(issues))

    def test_bom_and_ragged_row(self):
        issues = self.fixture(b'\xef\xbb\xbfid,note\n1,a\n2\n')
        self.assertEqual([(i.code, i.line) for i in issues], [("row-width", 3)])

    def test_strict_quoting(self):
        issues = self.fixture(b'id,note\n1,"secret\n')
        self.assertEqual([(i.code, i.line) for i in issues], [("invalid-csv", 2)])
        self.assertNotIn("secret", repr(issues))

    def test_path_traversal(self):
        self.contract.write_text('{"tables":{"a":{"file":"../private.csv","columns":{"id":{"type":"text"}}}}}')
        with self.assertRaisesRegex(ContractError, "escapes"):
            load_contract(self.contract)

    def test_contract_duplicate_members_are_errors(self):
        self.contract.write_text('{"tables":{},"tables":{}}')
        with self.assertRaisesRegex(ContractError, "duplicate"):
            load_contract(self.contract)

    def test_broken_parent_suppresses_unreliable_missing_reference(self):
        docs = {"tables": {
            "parent": {"file": "parent.csv", "columns": {"id": {"type": "integer"}}, "primary_key": ["id"]},
            "child": {"file": "child.csv", "columns": {"a": {"type": "integer"}},
                      "foreign_keys": [{"columns": ["a"], "references": "parent"}]},
        }}
        self.contract.write_text(json.dumps(docs))
        (self.path / "parent.csv").write_text("id\nno\n")
        (self.path / "child.csv").write_text("a\n1\n")
        self.assertEqual([i.code for i in verify(load_contract(self.contract))], ["type-drift"])

    def test_conservative_type_rules(self):
        for string, kind in [("2.0", "integer"), ("NaN", "decimal"), ("1e4", "decimal"),
                             ("TRUE", "boolean"), ("2026-02-29", "date")]:
            self.assertFalse(valid(string, kind), string)
        for string, kind in [("+002", "integer"), ("-1.00", "decimal"), ("true", "boolean"),
                             ("2028-02-29", "date")]:
            self.assertTrue(valid(string, kind), string)


class CliTests(unittest.TestCase):
    def cli(self, path):
        return subprocess.run([sys.executable, str(ROOT / "csv_schema_drift.py"),
                               "--format", "json", str(path)], capture_output=True, text=True)

    def test_end_to_end_good(self):
        result = self.cli(ROOT / "examples/good/contract.json")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads(result.stdout), {"ok": True, "findings": []})

    def test_end_to_end_bad(self):
        result = self.cli(ROOT / "examples/bad/contract.json")
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertNotIn("secret-price", result.stdout)
        self.assertNotIn("SECRET-DEPOT", result.stdout)
        findings = json.loads(result.stdout)["findings"]
        self.assertEqual({(f["line"], f["code"]) for f in findings},
                         {(3, "duplicate-key"), (3, "type-drift"), (3, "required-value"),
                          (4, "missing-reference"), (5, "partial-reference"), (5, "type-drift")})

    def test_missing_contract(self):
        result = self.cli(ROOT / "nonexistent.json")
        self.assertEqual(result.returncode, 2)
        self.assertIn("cannot read contract", json.loads(result.stdout)["error"])
