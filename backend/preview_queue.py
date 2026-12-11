"""Bounded in-memory overflow for interactive preview requests."""

import secrets
import threading
import time
from collections import deque
from dataclasses import dataclass


@dataclass
class Preview:
    owner: str
    operation: object
    expires_at: float
    result: tuple | None = None


class PreviewQueue:
    def __init__(self, slots, maximum=48):
        self.slots = slots
        self.maximum = maximum
        self.lock = threading.Lock()
        self.jobs = {}
        self.pending = deque()
        self.worker = None

    def has_pending(self):
        with self.lock:
            self.expire()
            return bool(self.pending)

    def metrics(self):
        with self.lock:
            self.expire()
            return {"waiting": len(self.pending), "max_waiting": self.maximum}

    def submit(self, owner, operation):
        with self.lock:
            self.expire()
            if sum(job.result is None for job in self.jobs.values()) >= self.maximum:
                return None
            if len(self.jobs) >= 2 * self.maximum:
                oldest = next(ticket for ticket, job in self.jobs.items() if job.result is not None)
                del self.jobs[oldest]
            ticket = secrets.token_hex(16)
            self.jobs[ticket] = Preview(owner, operation, time.monotonic() + 90)
            self.pending.append(ticket)
            position = len(self.pending)
            if self.worker is None:
                self.worker = threading.Thread(target=self.work, daemon=True)
                self.worker.start()
            return ticket, position

    def expire(self):
        now = time.monotonic()
        expired = {ticket for ticket, job in self.jobs.items() if job.expires_at <= now}
        for ticket in expired:
            self.jobs.pop(ticket)
        self.pending = deque(ticket for ticket in self.pending if ticket not in expired)

    def poll(self, owner, ticket):
        with self.lock:
            self.expire()
            job = self.jobs.get(ticket)
            if not job or job.owner != owner:
                return None
            if job.result is not None:
                return job.result
            position = self.pending.index(ticket) + 1 if ticket in self.pending else 0
            return {"status": "queued" if position else "running", "queue_position": position}, 202

    def work(self):
        while True:
            with self.lock:
                self.expire()
                if not self.pending:
                    self.worker = None
                    return
            with self.slots:
                with self.lock:
                    self.expire()
                    if not self.pending:
                        continue
                    ticket = self.pending.popleft()
                    job = self.jobs[ticket]
                result = job.operation()
            with self.lock:
                if ticket in self.jobs:
                    job.result = result
                    job.operation = None
                    job.expires_at = time.monotonic() + 45
