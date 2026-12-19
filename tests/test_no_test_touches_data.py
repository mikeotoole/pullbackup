# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 Mike O'Toole
"""conftest isolates settings.data_dir; nothing in the suite reaches /data."""
import os
import sqlite3
from pathlib import Path

import pytest
import sqlalchemy

from conftest import DATA_ACCESS_ATTEMPTS
from pullbackup import db
from pullbackup.config import settings


def test_data_dir_is_a_per_test_tmp_path_and_exists(tmp_path):
    assert Path(settings.data_dir).is_relative_to(tmp_path)
    assert Path(settings.data_dir).is_dir()


def test_the_module_level_engine_is_not_on_data():
    assert not Path(db.engine.url.database).is_relative_to("/data")


def test_init_db_runs_without_touching_data():
    db.init_db()
    assert not Path(settings.data_dir).is_relative_to("/data")


@pytest.mark.parametrize(
    "touch",
    [
        lambda: open("/data/x"),
        lambda: Path("/data/x").open("w"),
        lambda: Path("/data").mkdir(),
        lambda: os.listdir("/data"),
        lambda: open("//data/x"),
        lambda: sqlite3.connect("/data/x.db"),
        lambda: sqlite3.connect("file:/data/x.db?mode=ro", uri=True),
        lambda: sqlalchemy.create_engine("sqlite:////data/x.db").connect(),
    ],
)
def test_the_guard_records_an_attempt_to_reach_data(touch):
    """The autouse fixture fails any test that does this; prove it records it."""
    assert not DATA_ACCESS_ATTEMPTS
    try:
        touch()
    except (OSError, sqlite3.Error, sqlalchemy.exc.SQLAlchemyError):
        pass
    assert DATA_ACCESS_ATTEMPTS
    del DATA_ACCESS_ATTEMPTS[:]  # this test made the attempt on purpose
