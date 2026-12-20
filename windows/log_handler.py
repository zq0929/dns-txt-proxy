import logging
from collections import deque


class RingBufferHandler(logging.Handler):
    def __init__(self, maxlen=2000):
        super().__init__()
        self.maxlen = maxlen
        self.buffer = deque(maxlen=maxlen)
        # 累计写入条数。deque 满了会丢弃最旧的记录，len(buffer) 会停在 maxlen，
        # 仅靠 len() 无法判断是否有新日志进来（界面会从此不再刷新）。
        self.total = 0
        self.setFormatter(logging.Formatter(
            '[%(asctime)s] %(levelname)s: %(message)s',
            datefmt='%Y-%m-%d %H:%M:%S'
        ))

    def emit(self, record):
        try:
            self.buffer.append(self.format(record))
            self.total += 1
        except Exception:
            self.handleError(record)

    def get_all(self):
        return list(self.buffer)

    def get_total(self):
        return self.total
