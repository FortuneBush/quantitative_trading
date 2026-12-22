"""启动界面：python -m q_platform.web --port 8899（只绑定 127.0.0.1）。"""

from __future__ import annotations

import argparse
import logging
from pathlib import Path

from q_platform.web.server import serve


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(prog="python -m q_platform.web", description="量化研究台界面")
    parser.add_argument("--data", default="data")
    parser.add_argument("--port", type=int, default=8899)
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    serve(Path(args.data), args.port)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
