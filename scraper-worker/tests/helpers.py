import os
import time
from multiprocessing.queues import Queue


def put_payload(n: int, q: "Queue[dict[str, str]]") -> None:
    q.put({"html": "x" * n})


def sleep_forever(q: "Queue[dict[str, str]]") -> None:
    os.setpgrp()
    time.sleep(3600)


def exit_silently(q: "Queue[dict[str, str]]") -> None:
    return None
