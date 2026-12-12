"""Run with Python and PostgreSQL 17 binaries on PATH to regenerate compare_dumps/."""

import os
import shutil
from pathlib import Path
from subprocess import run
from tempfile import TemporaryDirectory


def generate(destination: Path) -> None:
    # A short, private socket directory also works with macOS's path length limit.
    with TemporaryDirectory(prefix="ledger-pg-", dir="/tmp") as work:
        directory = Path(work)
        data = directory / "data"
        env = {
            "PATH": os.environ["PATH"],
            "HOME": work,
            "LC_ALL": "C",
            "PGHOST": work,
            "PGUSER": "fixture_user",
            "PGDATABASE": "postgres",
        }
        for binary in ("initdb", "pg_ctl", "pg_dump"):
            version = run([binary, "--version"], env=env, check=True,
                          capture_output=True, text=True).stdout.split()
            if version[2].split(".")[0] != "17":
                raise RuntimeError(f"PostgreSQL 17 required: {' '.join(version)}")

        run(["initdb", "-D", data, "-U", "fixture_user", "--no-locale",
             "--encoding=UTF8", "-A", "trust"], env=env, check=True)
        control = ["pg_ctl", "-D", data, "-w"]
        log = directory / "postgres.log"
        try:
            run([*control, "-l", log, "-o",
                 f"-c listen_addresses='' -c unix_socket_directories='{work}'",
                 "start"], env=env, check=True)
            for name, ddl in (
                ("before", "CREATE TABLE public.samples "
                           "(id integer, audit_note text, reading integer);"),
                ("after", "ALTER TABLE public.samples DROP COLUMN audit_note; "
                          "ALTER TABLE public.samples ALTER COLUMN reading TYPE bigint; "
                          "ALTER TABLE public.samples ADD COLUMN label text;"),
            ):
                run(["psql", "-X", "-v", "ON_ERROR_STOP=1", "-c", ddl],
                    env=env, check=True)
                run(["pg_dump", "--format=plain", "--schema-only", "--no-owner",
                     "--no-privileges", "--table=public.samples", "--file",
                     directory / f"{name}.sql"], env=env, check=True)
        finally:
            if (data / "postmaster.pid").exists():
                run([*control, "-m", "immediate", "stop"], env=env, check=True)
            if log.exists():
                print(log.read_text())

        destination.mkdir(exist_ok=True)
        for name in ("before.sql", "after.sql"):
            shutil.copyfile(directory / name, destination / name)


if __name__ == "__main__":
    generate(Path(__file__).with_name("compare_dumps"))
