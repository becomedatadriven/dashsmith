"""The CSV and XLSX writers in static/export.js, run under node."""

import base64
import json
import shutil
import subprocess
from pathlib import Path

import pytest

EXPORT_JS = Path(__file__).parent.parent / "src" / "dashsmith" / "static" / "export.js"

pytestmark = pytest.mark.skipif(shutil.which("node") is None, reason="node is not installed")


def call(expr: str, setup: str = ""):
    """Load export.js with a bare `window` after running `setup`, evaluate `expr` and return its JSON-decoded
    value."""
    script = (
        "globalThis.window = globalThis;"
        f"{setup}"
        f"require(process.argv[1]);"
        f"const out = (() => {expr})();"
        "process.stdout.write(JSON.stringify(out));"
    )
    done = subprocess.run(["node", "-e", script, str(EXPORT_JS)], capture_output=True, text=True, check=True)
    return json.loads(done.stdout)


def test_csv_quotes_and_bom():
    rows = [{"a": "x,y", "b": 'say "hi"', "c": None}, {"a": "line\nbreak", "b": 2, "c": {"k": 1}}]
    out = call(f"dashExport.csv({json.dumps(rows)})")
    assert out == '﻿a,b,c\r\n"x,y","say ""hi""",\r\n"line\nbreak",2,"{""k"":1}"\r\n'


def test_csv_of_no_rows_is_the_bom_only():
    assert call("dashExport.csv([])") == "﻿"


def test_columns_append_late_keys():
    assert call('dashExport.columns([{"a":1},{"b":2,"a":3}])') == ["a", "b"]


def test_xlsx_reads_back(tmp_path):
    openpyxl = pytest.importorskip("openpyxl")
    rows = [{"a": "x & <y>", "b": 1.5, "c": True}, {"a": None, "b": 3, "c": "\x01ok"}]
    b64 = call(f"Buffer.from(dashExport.xlsx({json.dumps(rows)})).toString('base64')")
    path = tmp_path / "f.xlsx"
    path.write_bytes(base64.b64decode(b64))
    sheet = openpyxl.load_workbook(path).active
    values = [tuple(c.value for c in row) for row in sheet.iter_rows()]
    assert values == [("a", "b", "c"), ("x & <y>", 1.5, True), (None, 3, "ok")]
    assert isinstance(values[2][1], int | float)


def test_file_name():
    out = call('dashExport.fileName("sales", "Top Towns, 2025", "csv", new Date("2026-12-09T10:00:00Z"))')
    assert out == "sales-top-towns-2025-2026-12-09.csv"


@pytest.mark.parametrize(
    ("label", "title"),
    [
        ("Monthly revenue and costs, A&B", "Monthly revenue and costs, A&B"),
        ("Revenue / month: Q1", "Revenue month Q1"),
        ("'[]'", "Data"),
    ],
)
def test_xlsx_sheet_name_is_valid(tmp_path, label, title):
    openpyxl = pytest.importorskip("openpyxl")
    data = call(f"Buffer.from(dashExport.xlsx([{{a: 1}}], {json.dumps(label)})).toString('base64')")
    path = tmp_path / "out.xlsx"
    path.write_bytes(base64.b64decode(data))
    assert openpyxl.load_workbook(path).sheetnames == [title[:31]]


def test_dates_are_iso_text():
    out = call("dashExport.csv([{d: new Date(Date.UTC(2026, 11, 9, 10))}, {d: new Date(NaN)}])")
    assert out == "﻿d\r\n2026-12-09T10:00:00.000Z\r\n\r\n"


@pytest.mark.parametrize(
    ("label", "expected"),
    [
        ("Țări și orașe", "demo-tari-si-orase-2026-12-09.csv"),
        ("Ţări şi oraşe", "demo-tari-si-orase-2026-12-09.csv"),
        ("Crème brûlée", "demo-creme-brulee-2026-12-09.csv"),
        ("Города", "demo-data-2026-12-09.csv"),
        ("", "demo-data-2026-12-09.csv"),
    ],
)
def test_file_name_folds_accents_and_falls_back_to_data(label, expected):
    out = call(f'dashExport.fileName("demo", {json.dumps(label)}, "csv", new Date(2026, 11, 9))')
    assert out == expected


def call_with_dash(expr: str):
    """Like `call`, with a stub `dash` and `document` so the browser half of export.js loads; saved files are
    recorded in `saved` as [name, type]."""
    stubs = (
        "globalThis.saved = [];"
        "const node = () => ({append() {}, remove() {}, click() { saved.push([this.download, this.type]); },"
        " addEventListener() {}, setAttribute() {}, querySelector() { return null; }, style: {}, dataset: {}});"
        "globalThis.document = {addEventListener() {}, querySelectorAll() { return []; }, createElement: node,"
        " body: node(), documentElement: {hasAttribute() { return false; }}};"
        "globalThis.addEventListener = () => {};"
        "globalThis.Blob = class { constructor(parts, opts) { this.type = opts.type; } };"
        "URL.createObjectURL = (b) => b.type; URL.revokeObjectURL = () => {};"
        "globalThis.setTimeout = () => {};"
        "globalThis.dash = {manifest: {slug: 'demo'}, onData() {},"
        " data: (name) => ({status: 'ok', data: [{name, n: 1}]})};"
    )
    return call(f"{{ {expr} }}", setup=stubs)


def test_download_saves_csv_and_xlsx():
    out = call_with_dash(
        "dash.download('towns'); dash.download('towns', {format: 'xlsx', rows: 'all', all: 'all_towns'});"
        "return saved.map(([name]) => name.replace(/\\d{4}-\\d{2}-\\d{2}/, 'DAY'));"
    )
    assert out == ["demo-towns-DAY.csv", "demo-towns-DAY.xlsx"]


@pytest.mark.parametrize(
    ("options", "message"),
    [
        ({"format": "pdf"}, "format"),
        ({"format": "CSV"}, "format"),
        ({"rows": "visible"}, "rows"),
    ],
)
def test_download_rejects_unknown_options(options, message):
    out = call_with_dash(
        f"try {{ dash.download('towns', {json.dumps(options)}); return ['saved', saved]; }}"
        " catch (err) { return [err.constructor.name, err.message, saved]; }"
    )
    assert out[0] == "Error"
    assert message in out[1]
    assert out[2] == []


# Control and format characters that read as nothing, or as a space, in an editor.
INVISIBLE = {"Cc", "Cf", "Co", "Cn", "Cs", "Zl", "Zp", "Zs"}


def test_source_has_no_invisible_characters():
    import unicodedata

    text = EXPORT_JS.read_bytes().decode("utf-8")
    found = [
        (line, f"U+{ord(ch):04X}")
        for line, content in enumerate(text.splitlines(), 1)
        for ch in content
        if ch not in "\t " and unicodedata.category(ch) in INVISIBLE
    ]
    assert found == []


@pytest.mark.parametrize(
    ("key", "index", "count", "expected"),
    [
        ("ArrowDown", 0, 3, 1),
        ("ArrowDown", 2, 3, 0),
        ("ArrowUp", 0, 3, 2),
        ("ArrowUp", 2, 3, 1),
        ("Home", 2, 3, 0),
        ("End", 0, 3, 2),
        ("ArrowDown", 0, 1, 0),
        ("Tab", 0, 3, None),
        ("a", 1, 3, None),
    ],
)
def test_menu_keys_move_focus(key, index, count, expected):
    assert call(f"dashExport.menuIndex({json.dumps(key)}, {index}, {count})") == expected


@pytest.mark.parametrize(
    ("result", "text"),
    [
        ({"status": "ok", "data": [{"a": 1}]}, "1 row"),
        ({"status": "ok", "data": [{"a": 1}] * 1200}, "1,200 rows"),
        (
            {"status": "ok", "data": [{"a": 1}] * 100, "truncated": True},
            "100 rows: the first only, at the view's row cap",
        ),
        ({"status": "loading", "data": None}, "The data is still loading."),
        ({"status": "error", "data": None, "error": "boom"}, "Not available: boom"),
    ],
)
def test_row_count_says_when_a_view_stopped_at_its_cap(result, text):
    assert call(f"dashExport.rowCount({json.dumps(result)})") == text
