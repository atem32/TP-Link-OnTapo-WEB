import shutil
import subprocess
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


@pytest.fixture(scope="module")
def footage(tmp_path_factory):
    if not shutil.which("ffmpeg"):
        pytest.skip("FFmpeg is required for media integration tests")
    target = tmp_path_factory.mktemp("fixtures") / "microSD.ts"
    subprocess.run(
        [
            "ffmpeg",
            "-v",
            "error",
            "-f",
            "lavfi",
            "-i",
            "testsrc2=size=480x270:rate=15",
            "-t",
            "8",
            "-an",
            "-c:v",
            "libx264",
            "-threads",
            "2",
            "-g",
            "15",
            "-preset",
            "ultrafast",
            "-qp",
            "5",
            "-f",
            "mpegts",
            str(target),
        ],
        check=True,
    )
    return target
