"""Build clean per-category question workbooks for the grade 5 / grade 6 tournaments.

Source files (raw, as received):
    data/خامسه وسادسه/5.xlsx          -> one sheet per category
    data/خامسه وسادسه/مسابقة 6.xlsx   -> one sheet, categories are title rows

Output (imported automatically by app/seed.py on startup):
    output/final/عباقرة_خامسه/<category>.xlsx
    output/final/عباقرة_سادسه/<category>.xlsx

Usage:
    python scripts/build_grade_workbooks.py
"""
from __future__ import annotations

import sys
from pathlib import Path

import openpyxl

BASE = Path(__file__).resolve().parent.parent
SRC_DIR = BASE / "data" / "خامسه وسادسه"
OUT_DIR = BASE / "output" / "final"
HEADER = ("رقم السؤال", "السؤال", "الإجابة الصحيحة")

GRADE5_DIR = "عباقرة_خامسه"
GRADE6_DIR = "عباقرة_سادسه"

# Title rows in the grade-6 sheet -> category name used in the app.
GRADE6_TITLES = {
    "أبونا إسحق": "أبونا إسحق",
    "أبونا يعقوب (المصارع)": "أبونا يعقوب",
    "يوسف الصديق": "يوسف الصديق",
    "موسى النبي والخروج (المنتشل من الماء)": "موسى النبي",
    "يشوع بن نون": "يشوع بن نون",
    "عصر القضاة": "عصر القضاة",
}


def _clean(value) -> str:
    return "" if value is None else " ".join(str(value).split())


def _file_name(category: str) -> str:
    return category.replace(" ", "_").replace("(", "").replace(")", "") + ".xlsx"


def read_grade5(path: Path) -> dict[str, list[tuple[str, str]]]:
    """Every sheet is a category; rows start under the 'م' header row."""
    wb = openpyxl.load_workbook(path, read_only=True, data_only=True)
    out: dict[str, list[tuple[str, str]]] = {}
    for ws in wb.worksheets:
        category = _clean(ws.title)
        rows: list[tuple[str, str]] = []
        started = False
        for raw in ws.iter_rows(values_only=True):
            first = _clean(raw[0] if raw else None)
            if not started:
                started = first == "م"
                continue
            q = _clean(raw[1] if len(raw) > 1 else None)
            a = _clean(raw[2] if len(raw) > 2 else None)
            if q and a:
                rows.append((q, a))
        out[category] = rows
    wb.close()
    return out


def read_grade6(path: Path) -> dict[str, list[tuple[str, str]]]:
    """Single sheet; a row whose only value is a known title starts a category."""
    wb = openpyxl.load_workbook(path, read_only=True, data_only=True)
    ws = wb.worksheets[0]
    out: dict[str, list[tuple[str, str]]] = {}
    current: str | None = None
    for raw in ws.iter_rows(values_only=True):
        cells = [_clean(c) for c in raw]
        first, q, a = (cells + ["", "", ""])[:3]
        if first in GRADE6_TITLES and not q and not a:
            current = GRADE6_TITLES[first]
            out.setdefault(current, [])
            continue
        if first == "#" or not current:
            continue
        if q and a:
            out[current].append((q, a))
    wb.close()
    missing = set(GRADE6_TITLES.values()) - set(out)
    if missing:
        raise SystemExit(f"grade 6: category title rows not found: {sorted(missing)}")
    return out


def write_category(folder: Path, category: str, rows: list[tuple[str, str]]) -> Path:
    folder.mkdir(parents=True, exist_ok=True)
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = category[:31]
    ws.sheet_view.rightToLeft = True
    ws.append(HEADER)
    for i, (q, a) in enumerate(rows, start=1):
        ws.append((i, q, a))
    ws.column_dimensions["B"].width = 90
    ws.column_dimensions["C"].width = 40
    dest = folder / _file_name(category)
    wb.save(dest)
    return dest


def build() -> dict[str, dict[str, str]]:
    """Return {tournament_dir: {category: relative workbook path}}."""
    result: dict[str, dict[str, str]] = {}
    for dirname, data in (
        (GRADE5_DIR, read_grade5(SRC_DIR / "5.xlsx")),
        (GRADE6_DIR, read_grade6(SRC_DIR / "مسابقة 6.xlsx")),
    ):
        result[dirname] = {}
        for category, rows in data.items():
            dest = write_category(OUT_DIR / dirname, category, rows)
            result[dirname][category] = dest.relative_to(BASE).as_posix()
            print(f"{dirname} | {category}: {len(rows)} questions -> {dest.name}")
    return result


if __name__ == "__main__":
    build()
    sys.exit(0)
