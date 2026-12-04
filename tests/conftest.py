"""Cách ly các lần chạy kiểm thử khỏi kho dữ liệu đang cấu hình trên máy."""

import pytest

import db


@pytest.fixture(autouse=True)
def local_repository(tmp_path, monkeypatch):
    monkeypatch.delenv("DATABASE_URL", raising=False)
    monkeypatch.setattr(db, "DB_PATH", tmp_path / "runs.db")
