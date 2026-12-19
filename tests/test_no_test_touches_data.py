# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 Mike O'Toole
"""conftest isolates settings.data_dir; nothing in the suite reaches /data."""
from pathlib import Path

from pullbackup import db
from pullbackup.config import settings


def test_data_dir_is_a_per_test_tmp_path(tmp_path):
    assert Path(settings.data_dir).is_relative_to(tmp_path)
    assert Path(settings.data_dir) != Path("/data")



def test_the_module_level_engine_is_not_on_data():
    database = Path(db.engine.url.database)
    assert not database.is_relative_to("/data")
    assert Path(settings.db_path).is_relative_to(settings.data_dir)


def test_the_suite_does_not_create_data_even_when_init_db_runs():
    db.init_db()
    assert Path(settings.data_dir).is_dir()
    assert not Path(settings.data_dir).is_relative_to("/data")
