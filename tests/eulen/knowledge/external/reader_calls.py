"""Functions `test_reader.py` sends to a reader's child processes.

In their own module because a child receives a function by name and imports it: a function
defined in a test module would import the whole test module, fixtures and all, in the child.
"""

from __future__ import annotations

import logging
import os
import sys
import time

logger = logging.getLogger("tests.reader_calls")


def double(value: int) -> int:
    return value * 2


def process_id(_: object) -> int:
    return os.getpid()


def sleep_then_echo(seconds: float) -> float:
    time.sleep(seconds)
    return seconds


def die(_: object) -> None:
    os._exit(3)


def run_out_of_memory(_: object) -> None:
    raise MemoryError


def hold(size: int) -> int:
    return len(bytearray(size))


def log_then_return(message: str) -> str:
    logger.warning("child says %s", message, extra={"reader_test_field": message})
    return message


def log_times(count: int) -> None:
    for number in range(count):
        logger.warning("line %d", number)


def raise_value_error(message: str) -> None:
    raise ValueError(message)


class TwoArgumentError(Exception):
    """An exception whose pickle cannot rebuild it: its constructor takes two arguments and its
    `args` hold one."""

    def __init__(self, first: str, second: str) -> None:
        super().__init__(f"{first} and {second}")


def raise_unportable(_: object) -> None:
    raise TwoArgumentError("one", "two")


def loaded(names: list[str]) -> list[str]:
    """Which of `names` the child has imported."""
    return [name for name in names if name in sys.modules]


def main_module(_: object) -> str | None:
    """The name the child's own main module was run as."""
    spec = sys.modules["__main__"].__spec__
    return None if spec is None else spec.name
