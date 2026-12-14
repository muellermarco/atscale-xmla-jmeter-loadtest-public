#!/usr/bin/env python3
"""Write the SQL connection settings of config/.env to a JMeter properties file.

Purpose
    The JDBC samplers of a plan read SQL_ENDPOINT, SQL_USER and SQL_PAT as
    JMeter properties. The run scripts pass them in a properties file (jmeter
    -q <file>) and not as -J arguments, so the access token does not show in
    the process list. The file is created with mode 600; the caller deletes it
    after the run.

Inputs
    config/.env: SQL_ENDPOINT (jdbc:postgresql://<host>:<port>/<database>),
                 SQL_USER, SQL_PAT
    argv[1]:     path of the properties file to write

Output
    The properties file. Exit code 1 and a message when a value is missing.

Run (from the repo root; the run scripts do this for you)
    python3 scripts/lib/sql_properties.py /tmp/atscale-sql.properties
"""
from __future__ import annotations

import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import _env  # noqa: E402

NAMES = ("SQL_ENDPOINT", "SQL_USER", "SQL_PAT")


def _escape(value: str) -> str:
    """Java properties escaping for a value: backslash, line breaks, leading blanks."""
    out = value.replace("\\", "\\\\").replace("\n", "\\n").replace("\r", "\\r")
    return "\\" + out if out[:1] in (" ", "\t") else out


def main() -> int:
    if len(sys.argv) != 2:
        print("usage: sql_properties.py <output.properties>", file=sys.stderr)
        return 1
    _env.load_env()
    missing = [n for n in NAMES if not os.environ.get(n)]
    if missing:
        print(f"The plan has SQL queries. Set {', '.join(missing)} in config/.env "
              "(README 'Configure the connection').", file=sys.stderr)
        return 1
    if not os.environ["SQL_ENDPOINT"].startswith("jdbc:postgresql://"):
        print("SQL_ENDPOINT must start with jdbc:postgresql://", file=sys.stderr)
        return 1
    path = Path(sys.argv[1])
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        for name in NAMES:
            f.write(f"{name}={_escape(os.environ[name])}\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
