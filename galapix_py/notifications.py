"""Queues that can wake a waiting consumer after publishing work."""

import queue
from typing import Callable


class DeliveryQueue(queue.Queue):
    def __init__(self) -> None:
        super().__init__()
        self.wakeup: Callable[[], None] | None = None

    def put(self, item, block=True, timeout=None) -> None:
        super().put(item, block=block, timeout=timeout)
        wakeup = self.wakeup
        if wakeup is not None:
            wakeup()
