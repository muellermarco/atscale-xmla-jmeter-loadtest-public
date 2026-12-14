# Bundled runtime

Committed here so a machine that can't install software (Java, JMeter) can
still run the test: `scripts/4-run/windows/run-test.bat` uses these directly instead of
anything on `PATH`. The JRE and JMeter are not needed on macOS/Linux — `scripts/4-run/mac/run-test.sh` there
still expects `jmeter` on `PATH` (see the main README's Install section).

| What | Version | Platform | Source |
|---|---|---|---|
| `jre-windows-x64/` | Eclipse Temurin JRE 21.0.12.1+1 | Windows x64 | https://adoptium.net (GPLv2 with Classpath Exception) |
| `apache-jmeter-5.6.3/` | Apache JMeter 5.6.3 | any (pure Java) | https://jmeter.apache.org (Apache License 2.0) |
| `jdbc/postgresql-42.7.15.jar` | PostgreSQL JDBC driver 42.7.15 | any (pure Java) | https://jdbc.postgresql.org (BSD-2-Clause) |

The JDBC driver is used on every OS: the run scripts add it to JMeter's
classpath (`-Juser.classpath`) when a plan has SQL queries for the AtScale
PostgreSQL wire protocol endpoint. It was downloaded from Maven Central on
2026-12-14 and its SHA-1 checked against the published one
(`b914f940d45e3a661e9faab38b0091f432b65c27`).

The JRE and JMeter were downloaded fresh and their SHA-256/SHA-512 checksums verified
against the official Adoptium API / Apache download server before being
committed (2026-09-19) — see each project's own `licenses/`/`legal/`
directory for full license text. `apache-jmeter-5.6.3/docs/` and
`printable_docs/` were removed from the bundled copy (HTML/PDF
documentation, not needed to run headless) to keep the repo smaller;
everything needed to execute a test plan is intact.

To update either: download a fresh release, verify its published checksum,
extract it here replacing the old directory, and update this table.
