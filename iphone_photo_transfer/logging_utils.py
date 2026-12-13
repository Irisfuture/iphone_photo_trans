"""日志配置。"""

import logging
import os
import queue
import sys


class QueueLogHandler(logging.Handler):
    def __init__(self, message_queue: queue.Queue):
        super().__init__()
        self.message_queue = message_queue

    def emit(self, record):
        try:
            self.message_queue.put_nowait(self.format(record))
        except Exception:
            pass


def configure_logging(log_file: str = "", gui_queue: queue.Queue = None) -> logging.Logger:
    root = logging.getLogger()
    root.setLevel(logging.INFO)

    for handler in list(root.handlers):
        if getattr(handler, "_iphone_transfer_handler", False):
            root.removeHandler(handler)
            try:
                handler.close()
            except Exception:
                pass

    formatter = logging.Formatter(
        "%(asctime)s [%(levelname)s] %(message)s", datefmt="%Y-%m-%d %H:%M:%S"
    )

    if sys.stderr is not None:
        console = logging.StreamHandler(stream=sys.stderr)
        console.setFormatter(formatter)
        console._iphone_transfer_handler = True
        root.addHandler(console)

    if gui_queue is not None:
        gui_handler = QueueLogHandler(gui_queue)
        gui_handler.setFormatter(formatter)
        gui_handler._iphone_transfer_handler = True
        root.addHandler(gui_handler)

    if log_file:
        try:
            os.makedirs(os.path.dirname(log_file), exist_ok=True)
            file_handler = logging.FileHandler(log_file, encoding="utf-8")
            file_handler.setFormatter(formatter)
            file_handler._iphone_transfer_handler = True
            root.addHandler(file_handler)
        except OSError:
            pass

    return logging.getLogger("iphone_photo_transfer")
