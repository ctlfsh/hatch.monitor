import os
import signal
import time

from proc import write_result


def put_payload(n: int, path: str) -> None:
    write_result(path, {"html": "x" * n})


def sleep_forever(path: str) -> None:
    os.setpgrp()
    time.sleep(3600)


def exit_silently(path: str) -> None:
    return None


def die_while_writing(path: str) -> None:
    with open(f"{path}.partial", "w") as f:
        f.write("{")
    os.kill(os.getpid(), signal.SIGKILL)


def finish_then_hang(path: str) -> None:
    os.setpgrp()
    put_payload(5, path)
    time.sleep(3600)
