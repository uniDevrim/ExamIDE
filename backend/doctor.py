"""ExamIDE checks for the deployment host and the running backend service."""

import argparse
import os
import shutil
import sqlite3
import ssl
import subprocess
import sys
from contextlib import closing
from pathlib import Path
from urllib.request import ProxyHandler, build_opener

from dotenv import load_dotenv

from . import timemachine as tm
from .grader_transport import configured_sandbox


def docker_value(*args):
    return subprocess.check_output(["docker", *args], text=True, stderr=subprocess.DEVNULL, timeout=10).strip()


def check_secrets():
    names = [("SECRET_KEY", 32), ("EXAMIDE_ADMIN_TOKEN", 24), ("EXAMIDE_GRADER_TOKEN", 32)]
    if os.getenv("EXAMIDE_RESEARCH_KEY"):
        names.append(("EXAMIDE_RESEARCH_KEY", 32))
    values = [os.getenv(name, "") for name, _ in names]
    return all(len(value) >= length for value, (_, length) in zip(values, names)) and len(set(values)) == len(values)


def check_tls():
    directory = Path(os.getenv("EXAMIDE_TLS_DIR", "./nginx/tls"))
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.load_cert_chain(directory / "fullchain.pem", directory / "privkey.pem")
    return True


def check_image():
    observed = docker_value("image", "inspect", os.getenv("EXAMIDE_GRADER_IMAGE_REF", "exam-grader-iso"),
                            "--format", "{{.Id}}")
    expected = os.getenv("EXAMIDE_GRADER_IMAGE_ID", "")
    return bool(expected and observed == expected)


def check_database():
    database = Path(tm.DB_PATH).resolve()
    with closing(sqlite3.connect(database.as_uri() + "?mode=ro", uri=True)) as conn:
        tm.check_integrity(conn)
        return conn.execute("PRAGMA journal_mode").fetchone()[0] == "wal"


def check_grader():
    url = os.environ["EXAMIDE_GRADER_URL"].rstrip("/") + "/healthz"
    with build_opener(ProxyHandler({})).open(url, timeout=3) as response:
        return response.status == 204


def check_pool():
    pools = configured_sandbox().metrics()["pools"]
    return bool(pools) and all(pool["ready"] >= pool["target"] for pool in pools.values())


def check_assets():
    vendor = Path("frontend_client/vendor")
    return all((vendor / path).is_file() for path in (
        "monaco/vs/loader.js", "monaco/vs/base/worker/workerMain.js", "bootstrap/js/bootstrap.bundle.min.js",
        "bootstrap/css/bootstrap.min.css", "bootstrap-icons/fonts/bootstrap-icons.woff2",
    ))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=["doctor"])
    parser.add_argument("--scope", choices=["host", "service", "all"], default="all")
    parser.add_argument("--min-free-mib", type=int, default=1024)
    args = parser.parse_args()
    load_dotenv()
    tm.DB_PATH = os.getenv("EXAMIDE_DB_PATH", tm.DB_PATH)
    checks = [("secrets", check_secrets)]
    if args.scope in ("host", "all"):
        checks.extend([("tls_keypair", check_tls), ("docker_engine", lambda: docker_value(
            "version", "--format", "{{.Server.Version}}")), ("pinned_grader_image", check_image)])
    if args.scope in ("service", "all"):
        checks.extend([("database_wal_integrity", check_database), ("grader_health", check_grader),
                       ("pool_ready", check_pool), ("same_origin_assets", check_assets)])
    disk = Path(tm.DB_PATH).resolve().parent if args.scope == "service" else Path.cwd()
    checks.append(("disk_free", lambda: shutil.disk_usage(disk).free >= args.min_free_mib * 1024**2))
    failures = 0
    for name, check in checks:
        try:
            passed = bool(check())
        except Exception:
            passed = False
        print(f"{name}: {'OK' if passed else 'FAIL'}")
        failures += not passed
    return int(bool(failures))


if __name__ == "__main__":
    sys.exit(main())
