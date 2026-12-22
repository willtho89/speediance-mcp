"""Build from a deliberately dirty, temporary source tree and audit both archives."""

import shutil
import sqlite3
import subprocess
import sys
import tarfile
import tempfile
import zipfile
from contextlib import ExitStack, closing
from pathlib import Path, PurePosixPath


def main():
    root = Path(__file__).resolve().parents[1]
    with tempfile.TemporaryDirectory() as work, ExitStack() as stack:
        project = Path(work) / "project"
        shutil.copytree(root, project, ignore=shutil.ignore_patterns(".git", "dist", "build", ".venv", "__pycache__"))
        for directory in (project, project / "data", project / "src/speediance_mcp"):
            directory.mkdir(exist_ok=True)
            history = directory / "synthetic.db"
            db = stack.enter_context(closing(sqlite3.connect(history)))
            assert db.execute("PRAGMA journal_mode=wal").fetchone()[0] == "wal"
            db.execute("CREATE TABLE fixture (value TEXT)")
            db.execute("INSERT INTO fixture VALUES ('synthetic fixture only')")
            db.commit()
            for name in ("credentials.json", "library-en.json", "synthetic-secret.txt", ".env"):
                (directory / name).write_text("synthetic fixture only\n", encoding="utf-8")
            assert history.with_suffix(".db-wal").exists() and history.with_suffix(".db-shm").exists()
        dist = Path(work) / "dist"
        subprocess.run([sys.executable, "-m", "build", "--no-isolation", "--sdist", "--wheel",
                        "--outdir", str(dist), str(project)], check=True)
        wheel, = dist.glob("*.whl")
        sdist, = dist.glob("*.tar.gz")
        expected = {p.relative_to(project / "src").as_posix() for p in (project / "src/speediance_mcp").rglob("*.py")}
        expected.add("speediance_mcp/py.typed")
        with zipfile.ZipFile(wheel) as archive:
            code = set()
            for name in archive.namelist():
                path = PurePosixPath(name)
                if path.parts[0].endswith(".dist-info") and name.endswith(("/METADATA", "/WHEEL", "/RECORD",
                                                                           "/entry_points.txt", "/licenses/LICENSE")):
                    continue
                if name not in expected:
                    raise AssertionError(f"Unexpected wheel member: {name}")
                code.add(name)
            assert code == expected
        with tarfile.open(sdist) as archive:
            code = set()
            for member in archive.getmembers():
                name = PurePosixPath(*PurePosixPath(member.name).parts[1:]).as_posix()
                if member.isdir():
                    continue
                if not member.isfile():
                    raise AssertionError(f"Non-regular sdist member: {name}")
                if name.startswith("src/") and name[4:] in expected:
                    code.add(name[4:])
                elif not (name in {".gitignore", "LICENSE", "README.md", "CHANGELOG.md", "PKG-INFO", "pyproject.toml"}
                          or name.startswith("tests/") and name.endswith(".py")):
                    raise AssertionError(f"Unexpected sdist member: {name}")
            assert code == expected
    print("Wheel and sdist contain source and declared metadata, not synthetic runtime data.")


if __name__ == "__main__":
    main()
