"""Đối chiếu số trong câu trả lời với kết quả các run được trích dẫn."""

from __future__ import annotations

import argparse
import sqlite3
import sys
from pathlib import Path
from typing import Any

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import db
from verification import extract_run_ids, verify_results


def verify_answer(answer: str, db_path: Path | str | None = None) -> dict[str, Any]:
    """Đọc chứng cứ ở chế độ read-only, kể cả artifact và SQLite phiên bản cũ."""
    run_ids = extract_run_ids(answer)
    valid_ids = [rid for rid in run_ids if rid <= 2**63 - 1]
    repo = db.repository() if db_path is None else db.RunRepository(sqlite_path=Path(db_path))
    try:
        records = repo.get_runs(valid_ids, readonly=True)
    except (sqlite3.Error, db.StorageError, ValueError):
        records = {}
    return verify_results(answer, {rid: row["result"] for rid, row in records.items()})


def main(argv: list[str] | None = None) -> int:
    """Chạy bộ kiểm chứng từ đối số, file hoặc stdin."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("answer", nargs="?", help="Câu trả lời cần kiểm tra")
    parser.add_argument("--file", type=Path, help="Đọc câu trả lời từ file UTF-8")
    parser.add_argument("--db", type=Path, help="Chọn tệp SQLite thay cho DATABASE_URL")
    args = parser.parse_args(argv)
    if args.answer and args.file:
        parser.error("Chỉ dùng một trong answer hoặc --file.")
    if args.file:
        answer = args.file.read_text(encoding="utf-8")
    elif args.answer:
        answer = args.answer
    else:
        answer = sys.stdin.read()

    result = verify_answer(answer, args.db)
    print(f"run_id được trích dẫn: {', '.join(map(str, result['run_ids'])) or '(không có)'}")
    print(f"Số đã kiểm tra: {len(result['numbers_checked'])}")
    print(f"Số không khớp: {len(result['unmatched_numbers'])}")
    for item in result["unmatched_numbers"]:
        print(f"- Không tìm thấy trong kết quả công cụ: {item['text']}")
    if result["missing_run_ids"]:
        print(f"run_id không tìm thấy: {', '.join(map(str, result['missing_run_ids']))}")
    return 0 if result["verified"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
