"""Owned task lease, renewed while agent turns and checks run."""

from threading import Event, Thread

from .errors import StageBlocked, StateReconciliationError


class Lease:
    def __init__(self, store, job_id, owner, seconds):
        self.store, self.job_id, self.owner, self.seconds = store, job_id, owner, seconds
        self.stop = Event()
        self.lost = Event()
        self.thread = Thread(target=self._heartbeat, daemon=True)

    def _heartbeat(self):
        while not self.stop.wait(self.seconds / 3):
            try:
                if not self.store.renew(self.job_id, self.owner, self.seconds):
                    self.lost.set()
                    return
            except Exception:
                self.lost.set()
                return

    def check(self):
        if self.lost.is_set() or not self.store.owns(self.job_id, self.owner):
            raise StageBlocked("task lease ownership lost", "LeaseLost")

    def __enter__(self):
        self.thread.start()
        return self

    def __exit__(self, exc_type, exc, traceback):
        self.stop.set()
        self.thread.join()
        try:
            self.store.release(self.job_id, self.owner)
        except Exception:
            if not (isinstance(exc, StateReconciliationError) or
                    isinstance(exc, StageBlocked) and exc.code == "LeaseLost"):
                raise
