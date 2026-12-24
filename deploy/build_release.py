"""Build reproducible Bridge packages from a clean Git checkout."""

import argparse
import gzip
import os
import shutil
import subprocess
import sys
import tarfile
import tempfile
import tomllib
from pathlib import Path


def normalize_sdist(source, destination, epoch):
    with (
        tarfile.open(source, "r:gz") as original,
        destination.open("wb") as target,
        gzip.GzipFile(filename="", fileobj=target, mode="wb", mtime=epoch) as compressed,
        tarfile.open(fileobj=compressed, mode="w") as archive,
    ):
        for member in sorted(original, key=lambda member: member.name):
            member.pax_headers = {}
            member.mtime = epoch
            member.uid = member.gid = 0
            member.uname = member.gname = ""
            archive.addfile(member, original.extractfile(member) if member.isfile() else None)


def build(out, expected_tag):
    root = Path(__file__).resolve().parents[1]
    version = tomllib.loads((root / "pyproject.toml").read_text())["project"]["version"]
    tag = f"v{version}"
    if expected_tag and expected_tag != tag:
        raise SystemExit("Tag does not match package version.")
    if subprocess.check_output(
        ["git", "status", "--porcelain", "--untracked-files=normal"], cwd=root
    ).strip():
        raise SystemExit("Build from a clean Git checkout.")
    if subprocess.check_output(
        ["git", "ls-files", "--cached", "--ignored", "--exclude-standard"], cwd=root
    ).strip():
        raise SystemExit("Tracked files match a repository exclusion. Remove them before packaging.")
    if out.exists() and any(out.iterdir()):
        raise SystemExit("Use an empty output directory.")
    out.mkdir(parents=True, exist_ok=True)
    env = dict(os.environ)
    epoch = int(subprocess.check_output(["git", "show", "-s", "--format=%ct", "HEAD"], cwd=root))
    env.update(SOURCE_DATE_EPOCH=str(epoch), PYTHONHASHSEED="0", TZ="UTC", LC_ALL="C.UTF-8")
    prefix = f"tapo-cloud-bridge-{tag}"
    with tempfile.TemporaryDirectory() as work:
        staging = Path(work)
        archive = staging / "source.tar"
        with archive.open("wb") as target:
            subprocess.run(
                ["git", "archive", "--format=tar", f"--prefix={prefix}/", "HEAD"],
                cwd=root,
                stdout=target,
                check=True,
            )
        with tarfile.open(archive) as source:
            source.extractall(staging, filter="data")
        subprocess.run(
            [sys.executable, "-m", "build", "--wheel", "--sdist", "--outdir", str(staging)],
            cwd=staging / prefix,
            env=env,
            check=True,
        )
        with archive.open("rb") as source, (out / f"{prefix}.tar.gz").open("wb") as target:
            with gzip.GzipFile(filename="", fileobj=target, mode="wb", mtime=epoch) as compressed:
                shutil.copyfileobj(source, compressed)
        for package in staging.glob("*.tar.gz"):
            normalize_sdist(package, out / package.name, epoch)
        for package in staging.glob("*.whl"):
            shutil.copyfile(package, out / package.name)
        # Ship the exact tagged standalone installer alongside its checksum.
        # Never use the working-tree or latest-branch copy for a numbered release.
        shutil.copyfile(staging / prefix / "deploy/install.sh", out / "install.sh")
        (out / "install.sh").chmod(0o755)
    with (out / "install.sh.sha256").open("w") as checksum:
        subprocess.run(["sha256sum", "install.sh"], cwd=out, stdout=checksum, check=True)
    files = sorted(path for path in out.iterdir() if path.is_file())
    with (out / "SHA256SUMS").open("w") as checksums:
        subprocess.run(
            ["sha256sum", *(f"./{file.name}" for file in files)], cwd=out, stdout=checksums, check=True
        )


if __name__ == "__main__":
    os.umask(0o022)
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--tag")
    args = parser.parse_args()
    build(args.out.resolve(), args.tag)
