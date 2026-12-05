# CSV Schema Drift

Fail CI when a CSV export changes shape, contains invalid values, or refers to records missing from companion exports. Keep a small JSON contract next to your dataset so validation is repeatable without relying on type inference or a database.

Reports name the table, physical start line, and contracted columns, but never echo CSV cell contents or unknown headers. Run it locally or before an import. The CLI uses only the Python 3.10+ standard library.

## Try it

```sh
python csv_schema_drift.py examples/good/contract.json
python csv_schema_drift.py examples/bad/contract.json --format json
```

The inventory-and-shipments example shows a shipment that points to an inventory item via a composite depot/SKU key. The good export passes. The broken export produces six findings, with one line each for the bad fields and relationships:

```text
shipments:3: duplicate-key [shipment_id]: first occurrence at line 2
shipments:3: required-value [item_count]
shipments:3: type-drift [declared_value]: expected decimal
shipments:4: missing-reference [depot_code, inventory_sku]: no matching primary key in inventory
shipments:5: partial-reference [depot_code, inventory_sku]: fill all key fields or leave all optional fields empty
shipments:5: type-drift [ship_date]: expected date
```

## Contract format

```json
{
  "tables": {
    "locations": {
      "file": "locations.csv",
      "columns": {
        "location_id": {"type": "integer"},
        "label": {"type": "text", "required": true}
      },
      "primary_key": ["location_id"]
    },
    "orders": {
      "file": "orders.csv",
      "columns": {
        "order_id": {"type": "integer"},
        "ship_from": {"type": "integer"},
        "invoice_total": {"type": "decimal", "required": true}
      },
      "primary_key": ["order_id"],
      "foreign_keys": [
        {"columns": ["ship_from"], "references": "locations"}
      ]
    }
  }
}
```

- Files must live under the contract directory. Use comma-separated UTF-8 CSV (with an optional BOM), an exact header in the listed column order, and standard double-quoted fields. Quoted multiline cells are supported.
- Types are `text`, `integer`, `decimal`, `boolean` (lowercase `true` or `false`), and `date` (calendar-valid `YYYY-MM-DD`). Numeric types accept an optional sign, but no digit grouping, exponent notation, or surrounding whitespace. Text is not normalized.
- Empty or whitespace-only values are missing. Primary key fields are always required. Numeric keys compare by value, so `01` and `1` collide. If leading zeros identify different records, use `text`.
- A foreign key lists local columns in the order of the target's primary key. The types must match. All-blank optional foreign keys are ignored; partially blank composite keys fail. When a target file cannot supply a reliable primary-key index (for example, a malformed record or unreadable file), its dataset errors are reported without cascading missing-reference alerts.
- Rows are read sequentially. Primary keys, pending foreign-key lookups, and findings are stored in memory; very large datasets may need a disk-backed validator.

## CI and reports

```sh
python csv_schema_drift.py exports/contract.json --format json > schema-report.json
```

The JSON report contains `ok` and a sorted array of `findings`; configuration errors use an `error` string instead. A finding has `table`, `line`, `code`, `columns`, and `detail`. Lines are 1-based physical start lines, or null if not safely known, as with UTF-8 errors during buffered decoding. Contract table and column identifiers are included, so check whether those names may be shared before publishing CI artifacts.

| Exit | Meaning |
|---|---|
| 0 | All data files satisfy the contract |
| 1 | Dataset findings, including a missing or unreadable CSV |
| 2 | Invalid CLI arguments or an invalid/unreadable contract |

```sh
python -m unittest discover -s tests -v
```

MIT licensed.
