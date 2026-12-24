from pathlib import Path

import pytest

from tapo_bridge.config import private_dir
from tapo_bridge.db import DB
from tapo_bridge.security import SecretFiles


@pytest.fixture
def storage(tmp_path: Path):
    db = DB(tmp_path / "bridge.sqlite3")
    vault = SecretFiles(private_dir(tmp_path / "secrets"))
    yield db, vault
    db.close()
