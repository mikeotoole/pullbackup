# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 Mike O'Toole
from sqlmodel import SQLModel, Session, create_engine
from .config import settings

# check_same_thread=False because APScheduler and request handlers both touch the DB
engine = create_engine(
    f"sqlite:///{settings.db_path}",
    connect_args={"check_same_thread": False},
    echo=False,
)


def init_db() -> None:
    settings.data_dir.mkdir(parents=True, exist_ok=True)
    settings.log_dir.mkdir(parents=True, exist_ok=True)
    settings.ssh_dir.mkdir(parents=True, exist_ok=True)
    # importing models for side-effect (SQLModel.metadata registration)
    from . import models  # noqa: F401
    SQLModel.metadata.create_all(engine)
    # lightweight additive migrations (create_all won't ALTER existing tables)
    _ensure_columns()


def _ensure_columns() -> None:
    """Add new nullable/defaulted columns to existing SQLite tables."""
    wanted = {
        "task": [
            ("use_sudo", "BOOLEAN NOT NULL DEFAULT 0"),
            ("task_type", "VARCHAR NOT NULL DEFAULT 'rsync'"),
            ("syncoid_recursive", "BOOLEAN NOT NULL DEFAULT 1"),
            ("syncoid_no_sync_snap", "BOOLEAN NOT NULL DEFAULT 1"),
            ("syncoid_compress", "VARCHAR NOT NULL DEFAULT ''"),
            ("syncoid_extra_args", "VARCHAR NOT NULL DEFAULT ''"),
            ("syncoid_force_full", "BOOLEAN NOT NULL DEFAULT 0"),
            ("prune_keep_hourly", "INTEGER"),
            ("keep_daily", "INTEGER"),
            ("keep_weekly", "INTEGER"),
            ("keep_monthly", "INTEGER"),
            ("schedule_baseline_at", "DATETIME"),
            ("schedule_epoch_at", "DATETIME"),
            ("source_snapshot_prefix", "VARCHAR NOT NULL DEFAULT ''"),
            ("source_snapshot_max_age_hours", "INTEGER"),
            ("source_snapshot_tz", "VARCHAR NOT NULL DEFAULT 'UTC'"),
        ],
        "taskdue": [
            # Scheduling order for same-source fairness; existing rows start in
            # one tier and fall back to due_at order, exactly as before.
            ("queue_seq", "INTEGER NOT NULL DEFAULT 0"),
            ("coverage", "VARCHAR NOT NULL DEFAULT ''"),
            ("queue_grace_seconds", "INTEGER NOT NULL DEFAULT 0"),
            ("queue_grace_for", "DATETIME"),
        ],
        "run": [
            ("coverage", "VARCHAR NOT NULL DEFAULT ''"),
            ("omitted_count", "INTEGER"),
            ("prior_success_run_id", "INTEGER"),
            ("diagnostic", "VARCHAR NOT NULL DEFAULT ''"),
            ("source_snapshot", "VARCHAR NOT NULL DEFAULT ''"),
            ("source_snapshot_at", "DATETIME"),
            ("files_listed", "INTEGER"),
        ],
    }
    with engine.connect() as conn:
        for table, cols in wanted.items():
            existing = {r[1] for r in conn.exec_driver_sql(f"PRAGMA table_info({table})").fetchall()}
            if not existing:
                continue  # table absent (partial schema); create_all owns creation
            for name, ddl in cols:
                if name not in existing:
                    conn.exec_driver_sql(f"ALTER TABLE {table} ADD COLUMN {name} {ddl}")
        conn.commit()


def get_session():
    with Session(engine) as session:
        yield session
