"""Helpers shared by codex_ctl.py and agy_ctl.py: exit codes, prompt input, output and event logs."""

from __future__ import annotations

import argparse
import json
import sys
import time
from typing import Any, Callable, TextIO

EXIT_COMPLETED, EXIT_ERROR, EXIT_FAILED, EXIT_INTERRUPTED, EXIT_OVERLOADED, EXIT_TIMEOUT, EXIT_IDLE = 0, 1, 2, 3, 4, 5, 6
STATUS_BY_EXIT = {EXIT_COMPLETED: "completed", EXIT_FAILED: "failed", EXIT_INTERRUPTED: "interrupted",
                  EXIT_OVERLOADED: "overloaded", EXIT_TIMEOUT: "running", EXIT_IDLE: "idle"}


def read_prompt(args: argparse.Namespace) -> str:
    if args.file:
        with open(args.file, encoding="utf-8") as fh:
            return fh.read()
    if args.prompt == "-":
        return sys.stdin.read()
    if not args.prompt:
        sys.exit("prompt required (argument, '-' for stdin, or --file)")
    return args.prompt


def emit(args: argparse.Namespace, payload: dict[str, Any], human: str) -> None:
    print(json.dumps(payload, ensure_ascii=False) if args.json else human, flush=True)


def event_logger(args: argparse.Namespace) -> tuple[Callable[[str], None], TextIO | None]:
    """Return a line sink honoring --log (timestamped append) and -v (stderr), plus the open log file."""
    log = open(args.log, "a", encoding="utf-8") if args.log else None

    def on_line(line: str) -> None:
        stamped = time.strftime("[%H:%M:%S] ") + line
        if log:
            log.write(stamped + "\n")
            log.flush()
        if args.verbose:
            print(stamped, file=sys.stderr, flush=True)

    return on_line, log


def add_prompt_args(p: argparse.ArgumentParser) -> None:
    p.add_argument("prompt", nargs="?", help="prompt text, or '-' to read stdin")
    p.add_argument("-f", "--file", help="read prompt from a UTF-8 file")


def add_wait_args(p: argparse.ArgumentParser) -> None:
    p.add_argument("--timeout", type=float, default=0, help="seconds to wait; 0 = until the turn ends")
    p.add_argument("--idle", type=float, default=0,
                   help="return exit 6 when the running turn emits no event for this many seconds")
    p.add_argument("--log", help="append timestamped events to this file")
    p.add_argument("-v", "--verbose", action="store_true", help="stream events to stderr")


def utf8_stdio() -> None:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
        sys.stderr.reconfigure(encoding="utf-8")
