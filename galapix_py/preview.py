"""Periodic, cancellable preparation of a preview's private image cache."""

import argparse
import logging
import math
import subprocess
from threading import Event, Thread
from typing import Callable


def parse_prepare_interval(text: str) -> float:
    try:
        interval = float(text)
    except ValueError as error:
        raise argparse.ArgumentTypeError("prepare interval must be a non-negative number of seconds") from error
    if not math.isfinite(interval) or interval < 0:
        raise argparse.ArgumentTypeError("prepare interval must be a finite, non-negative number of seconds")
    return interval


def run_prepare_process(command: list[str], stop: Event) -> subprocess.CompletedProcess | None:
    """Capture prepare output while allowing the viewer to cancel on close."""
    if stop.is_set():
        return None
    with subprocess.Popen(command, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True) as process:
        try:
            while not stop.is_set():
                try:
                    stdout, stderr = process.communicate(timeout=0.2)
                    return subprocess.CompletedProcess(command, process.returncode, stdout, stderr)
                except subprocess.TimeoutExpired:
                    continue
        finally:
            if process.poll() is None:
                process.terminate()
                try:
                    process.communicate(timeout=2.0)
                except subprocess.TimeoutExpired:
                    process.kill()
                    process.communicate()
    return None


class PeriodicPreparer:
    """Wait between completed runs; a slow preparation never overlaps itself."""

    def __init__(self, interval: float, prepare: Callable[[Event], object]) -> None:
        if not math.isfinite(interval) or interval <= 0:
            raise ValueError("periodic preparation requires a positive, finite interval")
        self.interval = interval
        self.prepare = prepare
        self.stop_event = Event()
        self.thread = Thread(target=self._run, name="preview-prepare", daemon=True)

    def start(self) -> None:
        self.thread.start()

    def stop(self) -> None:
        self.stop_event.set()
        if self.thread.ident is not None:
            self.thread.join()

    def _run(self) -> None:
        while not self.stop_event.wait(self.interval):
            try:
                self.prepare(self.stop_event)
            except Exception:
                if not self.stop_event.is_set():
                    logging.getLogger(__name__).warning("Preview preparation failed; retrying after the interval", exc_info=True)
