"""Verify CSV files against a checked-in dataset contract."""
import argparse
import csv
from dataclasses import asdict, dataclass
from datetime import date
from decimal import Decimal, InvalidOperation
import json
from pathlib import Path
import re
import sys


class ContractError(ValueError):
    pass


TYPES = {"text", "integer", "decimal", "boolean", "date"}
NAME = re.compile(r"[a-zA-Z_][a-zA-Z0-9_-]*")
INTEGER = re.compile(r"[+-]?[0-9]+")
DECIMAL = re.compile(r"[+-]?(?:[0-9]+(?:\.[0-9]+)?|\.[0-9]+)")
ISO_DATE = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}")


def valid(value, kind):
    if kind == "integer":
        return INTEGER.fullmatch(value) is not None
    if kind == "decimal":
        return DECIMAL.fullmatch(value) is not None
    if kind == "boolean":
        return value in ("true", "false")
    if kind == "date":
        if not ISO_DATE.fullmatch(value):
            return False
        try:
            date.fromisoformat(value)
        except ValueError:
            return False
    return True


def canonical(value, kind):
    # Decimal equality gives equivalent numeric key spellings the same hash.
    if kind in {"integer", "decimal"} and value:
        return Decimal(value)
    return value


@dataclass(frozen=True)
class Table:
    path: Path
    columns: dict
    primary: tuple
    foreign: tuple


@dataclass(frozen=True)
class Issue:
    table: str
    line: int | None
    code: str
    columns: tuple
    detail: str


def load_contract(path):
    def unique_members(items):
        members = {}
        for key, value in items:
            if key in members:
                raise ContractError("duplicate JSON contract member")
            members[key] = value
        return members

    try:
        doc = json.loads(path.read_text(encoding="utf-8-sig"), object_pairs_hook=unique_members)
    except (OSError, ValueError, RecursionError) as error:
        raise ContractError(f"cannot read contract: {error}") from None
    if not isinstance(doc, dict) or set(doc) != {"tables"} or not isinstance(doc["tables"], dict) or not doc["tables"]:
        raise ContractError("contract must contain a nonempty tables object")
    tables = {}
    root = path.resolve().parent
    for name, data in doc["tables"].items():
        if not NAME.fullmatch(name):
            raise ContractError("invalid table name")
        if not isinstance(data, dict) or set(data) - {"file", "columns", "primary_key", "foreign_keys"}:
            raise ContractError(f"{name}: invalid table object")
        filename, columns = data.get("file"), data.get("columns")
        if not isinstance(filename, str) or not filename or "\x00" in filename or Path(filename).is_absolute():
            raise ContractError(f"{name}: file must be a relative path under the contract directory")
        file = (root / filename).resolve()
        if file == root or not file.is_relative_to(root):
            raise ContractError(f"{name}: file escapes the contract directory")
        if not isinstance(columns, dict) or not columns:
            raise ContractError(f"{name}: columns must be a nonempty object")
        for col, spec in columns.items():
            if not NAME.fullmatch(col) or not isinstance(spec, dict) or set(spec) - {"type", "required"}:
                raise ContractError(f"{name}: invalid column definition")
            if not isinstance(spec.get("type"), str) or spec["type"] not in TYPES or type(spec.get("required", False)) is not bool:
                raise ContractError(f"{name}.{col}: unknown type or invalid required flag")
        primary = key_columns(name, columns, data.get("primary_key", []))
        foreign = data.get("foreign_keys", [])
        if not isinstance(foreign, list):
            raise ContractError(f"{name}: expected a foreign_keys array")
        keys = []
        for fk in foreign:
            if not isinstance(fk, dict) or set(fk) != {"columns", "references"} or not isinstance(fk["references"], str):
                raise ContractError(f"{name}: invalid foreign key")
            local = key_columns(name, columns, fk["columns"])
            if not local:
                raise ContractError(f"{name}: foreign key cannot be empty")
            keys.append((local, fk["references"]))
        tables[name] = Table(file, columns, primary, tuple(keys))
    for name, table in tables.items():
        for columns, target in table.foreign:
            referenced = tables.get(target)
            if not referenced or len(columns) != len(referenced.primary):
                raise ContractError(f"{name}: invalid referenced table or key arity")
            if any(table.columns[l]["type"] != referenced.columns[r]["type"] for l, r in zip(columns, referenced.primary)):
                raise ContractError(f"{name}: foreign key types differ from referenced primary key")
    return tables


def key_columns(name, columns, keys):
    if not isinstance(keys, list) or not all(isinstance(key, str) and key in columns for key in keys) or len(keys) != len(set(keys)):
        raise ContractError(f"{name}: invalid or repeated key column")
    return tuple(keys)


def verify(tables):
    issues = []
    primary = {name: {} for name in tables}
    references = []
    incomplete = set()

    def report(name, code, line=None, columns=(), detail=""):
        issues.append(Issue(name, line, code, columns, detail))

    for name, table in tables.items():
        with_table(name, table, primary, references, incomplete, report)

    for source, line, cols, target, key in references:
        if target not in incomplete and key not in primary[target]:
            report(source, "missing-reference", line, cols, f"no matching primary key in {target}")

    return sorted(issues, key=lambda e: (e.table, e.line or 0, e.code, e.columns, e.detail))


def with_table(name, table, primary, references, incomplete, report):
    line = None
    try:
        with table.path.open(encoding="utf-8-sig", newline="") as file:
            reader = csv.reader(file, strict=True)
            head = next(reader, None)
            expected = tuple(table.columns)
            if not head:
                report(name, "missing-header", 1)
                incomplete.add(name)
                return
            if len(head) != len(set(head)):
                report(name, "duplicate-header", 1)
            missing = tuple(col for col in expected if col not in head)
            if missing:
                report(name, "missing-column", 1, missing)
            extras = sum(col not in table.columns for col in head)
            if extras:
                report(name, "unexpected-column", 1, detail=f"{extras} unexpected header field(s)")
            if not missing and not extras and len(head) == len(expected) and tuple(head) != expected:
                report(name, "header-order", 1, expected, "columns do not match contract order")
            if missing or len(head) != len(set(head)):
                incomplete.add(name)
                return
            while True:
                line = reader.line_num + 1
                row = next(reader, None)
                if row is None:
                    break
                if len(row) != len(head):
                    report(name, "row-width", line, detail=f"expected {len(head)} fields; found {len(row)}")
                    if table.primary:
                        incomplete.add(name)
                    continue
                raw = dict(zip(head, row))
                parsed = {}
                for col, spec in table.columns.items():
                    value = raw[col]
                    kind = spec["type"]
                    if not value.strip():
                        if spec.get("required", False) or col in table.primary:
                            report(name, "required-value", line, (col,))
                        else:
                            parsed[col] = None
                    elif not valid(value, kind):
                        report(name, "type-drift", line, (col,), f"expected {kind}")
                    else:
                        try:
                            parsed[col] = canonical(value, kind)
                        except InvalidOperation:
                            report(name, "type-drift", line, (col,), f"expected {kind}")
                if table.primary and all(col in parsed for col in table.primary):
                    key = tuple(parsed[col] for col in table.primary)
                    if key in primary[name]:
                        report(name, "duplicate-key", line, table.primary, f"first occurrence at line {primary[name][key]}")
                    else:
                        primary[name][key] = line
                elif table.primary:
                    incomplete.add(name)
                for cols, target in table.foreign:
                    if not all(col in parsed for col in cols):
                        continue
                    key = tuple(parsed[col] for col in cols)
                    if all(part is None for part in key):
                        continue
                    if any(part is None for part in key):
                        report(name, "partial-reference", line, cols, "fill all key fields or leave all optional fields empty")
                    else:
                        references.append((name, line, cols, target, key))
    except UnicodeDecodeError:
        # Buffered decoding can fail ahead of the current record. Do not guess the line.
        report(name, "invalid-utf8", detail="file could not be decoded as UTF-8")
        incomplete.add(name)
    except csv.Error:
        report(name, "invalid-csv", line, detail="malformed CSV or field exceeds parser limit")
        incomplete.add(name)
    except OSError:
        report(name, "unreadable-file", detail="could not open or read the CSV file")
        incomplete.add(name)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("contract", type=Path)
    parser.add_argument("--format", choices=("text", "json"), default="text")
    args = parser.parse_args(argv)
    try:
        findings = verify(load_contract(args.contract))
    except (ContractError, RuntimeError, OSError) as error:
        if args.format == "json":
            print(json.dumps({"ok": False, "error": str(error)}))
        else:
            print(f"csv-schema-drift: {error}", file=sys.stderr)
        return 2
    if args.format == "json":
        print(json.dumps({"ok": not findings, "findings": [asdict(f) for f in findings]}, indent=2))
    else:
        for finding in findings:
            where = f"{finding.table}:{finding.line}" if finding.line is not None else finding.table
            fields = f" [{', '.join(finding.columns)}]" if finding.columns else ""
            detail = f": {finding.detail}" if finding.detail else ""
            print(f"{where}: {finding.code}{fields}{detail}")
        print(f"{len(findings)} issue(s).")
    return int(bool(findings))


if __name__ == "__main__":
    sys.exit(main())
