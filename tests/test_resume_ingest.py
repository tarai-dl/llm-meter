from __future__ import annotations

import json

import pytest

import llm_meter.storage as storage
from llm_meter.__main__ import main
from llm_meter.storage import ingest_file, ingest_lines, report_from_db


def log_line(path: str, timestamp: str = "2026-12-02T02:00:00Z", status: int = 200) -> str:
    return json.dumps({
        "timestamp": timestamp,
        "ip": "203.0.113.10",
        "host": "api.example",
        "method": "POST",
        "path": path,
        "status": status,
    }) + "\n"


def test_resume_ingest_is_idempotent_and_reads_appended_lines(tmp_path):
    log = tmp_path / "gateway.log"
    db = tmp_path / "meter.db"
    first_line = log_line("/first")
    second_line = log_line("/second", "2026-12-02T02:01:00Z")
    log.write_text(first_line + second_line, encoding="utf-8")

    first = ingest_file(log, db, batch_size=1)

    assert first["parsed"] == 2
    assert first["inserted"] == 2
    assert first["start_offset"] == 0
    assert first["offset"] == log.stat().st_size
    assert first["reset"] is False

    unchanged = ingest_file(log, db)

    assert unchanged["parsed"] == 0
    assert unchanged["failed"] == 0
    assert unchanged["inserted"] == 0
    assert unchanged["start_offset"] == first["offset"]
    assert unchanged["offset"] == first["offset"]
    assert report_from_db(db).parsed == 2

    with log.open("a", encoding="utf-8") as handle:
        handle.write(log_line("/third", "2026-12-02T02:02:00Z"))

    appended = ingest_file(log, db)

    assert appended["inserted"] == 1
    assert appended["start_offset"] == first["offset"]
    report = report_from_db(db)
    assert report.parsed == 3
    assert report.paths["/third"] == 1


def test_resume_ingest_waits_for_a_partial_final_line(tmp_path):
    log = tmp_path / "gateway.log"
    db = tmp_path / "meter.db"
    complete = log_line("/complete")
    partial = log_line("/partial")
    log.write_text(complete + partial.removesuffix("\n"), encoding="utf-8")

    first = ingest_file(log, db)

    assert first["inserted"] == 1
    assert first["offset"] == len(complete.encode("utf-8"))
    assert report_from_db(db).parsed == 1

    with log.open("a", encoding="utf-8") as handle:
        handle.write("\n")

    second = ingest_file(log, db)

    assert second["start_offset"] == first["offset"]
    assert second["inserted"] == 1
    assert report_from_db(db).paths["/partial"] == 1


def test_resume_ingest_detects_file_rotation(tmp_path):
    log = tmp_path / "gateway.log"
    rotated = tmp_path / "gateway.log.1"
    db = tmp_path / "meter.db"
    log.write_text(log_line("/before-rotation"), encoding="utf-8")
    ingest_file(log, db)

    log.rename(rotated)
    log.write_text(log_line("/after-rotation"), encoding="utf-8")
    result = ingest_file(log, db)

    assert result["reset"] is True
    assert result["start_offset"] == 0
    assert result["inserted"] == 1
    report = report_from_db(db)
    assert report.parsed == 2
    assert report.paths["/before-rotation"] == 1
    assert report.paths["/after-rotation"] == 1


def test_resume_ingest_detects_truncation(tmp_path):
    log = tmp_path / "gateway.log"
    db = tmp_path / "meter.db"
    log.write_text(log_line("/old-one") + log_line("/old-two"), encoding="utf-8")
    ingest_file(log, db)

    log.write_text(log_line("/new"), encoding="utf-8")
    result = ingest_file(log, db)

    assert result["reset"] is True
    assert result["start_offset"] == 0
    assert result["inserted"] == 1
    assert report_from_db(db).parsed == 3


def test_resume_ingest_skips_bad_and_overlong_complete_lines(tmp_path):
    log = tmp_path / "gateway.log"
    db = tmp_path / "meter.db"
    log.write_text("bad line\n" + ("x" * 1100) + "\n" + log_line("/valid"), encoding="utf-8")

    first = ingest_file(log, db, max_line_length=1024)
    second = ingest_file(log, db, max_line_length=1024)

    assert first["parsed"] == 1
    assert first["failed"] == 2
    assert first["inserted"] == 1
    assert first["offset"] == log.stat().st_size
    assert second["failed"] == 0
    assert second["inserted"] == 0
    assert report_from_db(db).parsed == 1


def test_resume_checkpoint_and_rows_commit_per_batch(tmp_path, monkeypatch):
    log = tmp_path / "gateway.log"
    db = tmp_path / "meter.db"
    first_line = log_line("/first")
    log.write_text(
        first_line + log_line("/second") + log_line("/third"),
        encoding="utf-8",
    )
    original_insert_batch = storage._insert_batch
    calls = 0

    def fail_second_batch(conn, rows, source_state=None):
        nonlocal calls
        calls += 1
        if calls == 2:
            raise RuntimeError("simulated batch failure")
        original_insert_batch(conn, rows, source_state)

    monkeypatch.setattr(storage, "_insert_batch", fail_second_batch)
    with pytest.raises(RuntimeError, match="simulated batch failure"):
        ingest_file(log, db, batch_size=1)

    assert report_from_db(db).parsed == 1

    monkeypatch.setattr(storage, "_insert_batch", original_insert_batch)
    result = ingest_file(log, db, batch_size=1)

    assert result["start_offset"] == len(first_line.encode("utf-8"))
    assert result["inserted"] == 2
    assert report_from_db(db).parsed == 3


def test_resume_cli_treats_no_new_lines_as_success(tmp_path, capsys):
    log = tmp_path / "gateway.log"
    db = tmp_path / "meter.db"
    log.write_text(log_line("/first"), encoding="utf-8")
    argv = ["ingest", str(log), "--db", str(db), "--resume", "--json"]

    assert main(argv) == 0
    capsys.readouterr()
    assert main(argv) == 0

    payload = json.loads(capsys.readouterr().out)
    assert payload["inserted"] == 0
    assert payload["offset"] == log.stat().st_size


def test_resume_cli_rejects_stdin_and_follow(tmp_path):
    db = tmp_path / "meter.db"
    with pytest.raises(SystemExit, match="--resume requires a regular file"):
        main(["ingest", "-", "--db", str(db), "--resume"])
    with pytest.raises(SystemExit, match="--resume requires a regular file"):
        main(["ingest", "gateway.log", "--db", str(db), "--resume", "--follow"])


def test_report_limit_applies_to_hourly_json_and_text(tmp_path, capsys):
    log = tmp_path / "gateway.log"
    db = tmp_path / "meter.db"
    log.write_text(
        log_line("/old", "2026-12-02T01:00:00Z") + log_line("/new", "2026-12-02T02:00:00Z", 500),
        encoding="utf-8",
    )
    ingest_lines(log.read_text(encoding="utf-8").splitlines(), db)

    assert main(["report", "--db", str(db), "--limit", "1", "--json"]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["parsed_lines"] == 1
    assert payload["hourly"] == [{
        "hour": "2026-12-02T02",
        "requests": 1,
        "ok": 0,
        "client_errors": 0,
        "server_errors": 1,
    }]

    assert main(["report", "--db", str(db), "--limit", "1"]) == 0
    text = capsys.readouterr().out
    assert "2026-12-02T02:00" in text
    assert "2026-12-02T01:00" not in text
