"""Run the full ExamIDE factorial on a new loopback-only Compose project."""

import argparse
import csv
import os
import subprocess
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from uuid import uuid4

from benchmark import FUNCTION, performance


def main(args):
    project = "examide-factorial-" + uuid4().hex[:8]
    root = Path(__file__).resolve().parents[1]
    compose = ["docker", "compose", "-p", project, "-f", "docker-compose.yml",
               "-f", "tests/compose.smoke.yml", "-f", "tests/compose.unlimited.yml"]
    env = {
        **os.environ, "EXAMIDE_SMOKE_PORT": str(args.port),
        "EXAMIDE_GRADER_IMAGE_REF": "exam-grader-iso:" + project,
        "EXAMIDE_SAVE_GRACE_SECONDS": "5",
    }
    os.environ["EXAMIDE_ADMIN_TOKEN"] = "smoke-only-examide-admin-code"
    with args.output.open("x", newline="", encoding="utf-8") as output, TemporaryDirectory() as temporary:
        writer = csv.writer(output)
        try:
            for index, strategy in enumerate(("cold", "warm-single", "warm-batch")):
                env["EXAMIDE_EXECUTION_STRATEGY"] = strategy
                subprocess.run([
                    *compose, "up", "-d", "--wait", "--wait-timeout", "90", "--build" if index == 0 else "--no-build",
                ], cwd=root, env=env, check=True)
                for clients in args.clients:
                    for language in args.languages:
                        sample = Path(temporary) / "cell.csv"
                        performance(SimpleNamespace(
                            base=f"http://127.0.0.1:{args.port}", language=language, strategy=strategy,
                            clients=clients, warmups=args.warmups, repeats=args.repeats, output=sample,
                            rate_limit="off", docker_project=project if args.docker_stats else None,
                        ))
                        with sample.open(encoding="utf-8", newline="") as source:
                            rows = csv.reader(source)
                            header = next(rows)
                            if output.tell() == 0:
                                writer.writerow(header)
                            writer.writerows(rows)
                        output.flush()
        finally:
            subprocess.run([*compose, "down", "--volumes"], cwd=root, env=env, check=False)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--port", type=int, default=5084)
    parser.add_argument("--clients", nargs="+", type=int, default=[10, 30, 60, 90])
    parser.add_argument("--languages", nargs="+", choices=FUNCTION, default=list(FUNCTION))
    parser.add_argument("--warmups", type=int, default=3)
    parser.add_argument("--repeats", type=int, default=30)
    parser.add_argument("--docker-stats", action="store_true")
    main(parser.parse_args())
