"""Migrations create the schema expected by the application."""

from pathlib import Path

import app
from alembic import command
from alembic.autogenerate import compare_metadata
from alembic.config import Config
from alembic.migration import MigrationContext
from app.database.models import Base
from app.main import _alembic_config
from app.settings import Settings
from sqlalchemy import create_engine, text


def _include_object(obj, name, type_, reflected, compare_to):
    # This historical partial index is deliberately maintained outside ORM metadata.
    return not (type_ == "index" and name == "ix_jobs_one_active_per_item")


def test_fresh_database_matches_models(settings):
    cfg = _alembic_config(settings)
    command.upgrade(cfg, "head")
    engine = create_engine(settings.sync_database_url)
    try:
        with engine.connect() as connection:
            assert (
                compare_metadata(
                    MigrationContext.configure(
                        connection, opts={"include_object": _include_object}
                    ),
                    Base.metadata,
                )
                == []
            )
            index_sql = connection.execute(
                text("SELECT sql FROM sqlite_master WHERE name = 'ix_jobs_one_active_per_item'")
            ).scalar()
            assert isinstance(index_sql, str)
            assert "CREATE UNIQUE INDEX" in index_sql
            assert "WHERE ended_at IS NULL" in index_sql
    finally:
        engine.dispose()


def test_alembic_config_is_self_contained():
    cfg = _alembic_config(Settings())
    package = Path(app.__file__).parent

    assert cfg.config_file_name is None
    assert Path(cfg.get_main_option("script_location")) == package / "migrations"


def test_migrations_use_the_settings_database(tmp_path, monkeypatch):
    env_dir, app_dir = tmp_path / "env", tmp_path / "app % dir"
    app_dir.mkdir()
    monkeypatch.setenv("HAULARR_CONFIG_DIR", str(env_dir))

    command.upgrade(_alembic_config(Settings(config_dir=app_dir)), "head")

    assert (app_dir / "haularr.db").exists()
    assert not env_dir.exists()


def test_command_line_config_upgrades_without_ini_file(tmp_path, monkeypatch):
    # What `uv run alembic upgrade head` loads: pyproject.toml and a missing alembic.ini
    root = Path(app.__file__).parents[2]
    monkeypatch.setenv("HAULARR_CONFIG_DIR", str(tmp_path))

    command.upgrade(Config(root / "alembic.ini", toml_file=root / "pyproject.toml"), "head")

    assert (tmp_path / "haularr.db").exists()


def test_status_and_reason_migration(settings):
    cfg = _alembic_config(settings)
    command.upgrade(cfg, "0001")
    # Each row: before (status, error_code, error_detail, next_run_at),
    # after (status, reason, reason_detail, next_run_at).
    soon = "2026-01-01 00:00:00.000000"
    jobs = {
        "a": (
            ("waiting_library", "not_registered", "Not in library yet", soon),
            ("blocked", "not_in_library", "Not in library yet", None),
        ),
        "b": (
            ("retry_wait", "transfer_failed", None, soon),
            ("blocked", "error", "transfer_failed", soon),
        ),
        "c": (
            ("failed", "ftp_timeout", "Timed out", None),
            ("needs_attention", "error", "Timed out", None),
        ),
        "d": (("needs_attention", None, None, None), ("needs_attention", "error", None, None)),
        "e": (
            ("completed_with_warnings", "import_partial", "x", None),
            ("completed", None, None, None),
        ),
        "f": (("queued", "transfer_failed", "x", soon), ("queued", None, None, None)),
        "g": (
            ("skipped", "already_available", "x", None),
            ("skipped", "already_in_library", "x", None),
        ),
    }
    engine = create_engine(settings.sync_database_url)
    try:
        with engine.begin() as connection:
            for job_id, ((status, code, detail, next_run_at), _) in jobs.items():
                connection.execute(
                    text(
                        "INSERT INTO jobs (id, source_item_id, rule_id, config_snapshot_json,"
                        " priority, status, stage, attempts, next_run_at, created_at, updated_at,"
                        " error_code, error_detail, download_bytes_total, download_bytes_done)"
                        " VALUES (:id, :id, 'r', '{}', 0, :status, 'transfer', 0, :next_run_at,"
                        " :now, :now, :code, :detail, 0, 0)"
                    ),
                    {
                        "id": job_id,
                        "status": status,
                        "code": code,
                        "detail": detail,
                        "next_run_at": next_run_at,
                        "now": soon,
                    },
                )
            connection.execute(
                text(
                    "INSERT INTO stage_runs (id, job_id, stage, attempt, status, progress_json,"
                    " error_code, error_detail, metadata_json) VALUES ('s', 'a', 'check_library',"
                    " 1, 'needs_attention', '{}', 'awaiting_approval',"
                    " 'Waiting for you to start it', '{}')"
                )
            )

        command.upgrade(cfg, "head")

        with engine.connect() as connection:
            rows = connection.execute(
                text("SELECT id, status, reason, reason_detail, next_run_at FROM jobs")
            )
            assert {row[0]: tuple(row[1:]) for row in rows} == {
                job_id: after for job_id, (_, after) in jobs.items()
            }
            run = connection.execute(
                text("SELECT status, reason, reason_detail FROM stage_runs")
            ).one()
            assert tuple(run) == ("needs_attention", "approval", "Waiting for you to start it")
    finally:
        engine.dispose()
