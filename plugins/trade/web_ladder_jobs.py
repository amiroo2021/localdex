"""Installation-local WebTrade ladder execution and progress."""

import secrets
import threading
import time


class LadderBusy(RuntimeError):
    pass


class WebLadderJobs:
    """One active ladder per WebTrade server; no automatic retries."""

    def __init__(self):
        self._lock = threading.RLock()
        self._jobs = {}
        self._closed = False
        self._worker = None

    def start(self, owner, total, execute):
        with self._lock:
            if self._closed:
                raise LadderBusy("Ladder service unavailable")

            if self._worker is not None and self._worker.is_alive():
                raise LadderBusy("Another ladder is executing")

            now = time.monotonic()

            for key, job in list(self._jobs.items()):
                if job["finished"] and now - job["updated"] > 1800:
                    del self._jobs[key]

            if len(self._jobs) >= 128:
                raise LadderBusy("Ladder result capacity reached")

            job_id = secrets.token_hex(16)

            job = {
                "owner": owner,
                "total": int(total),
                "frame": None,
                "finished": False,
                "result": None,
                "updated": now,
            }

            self._jobs[job_id] = job

            def progress(frame):
                # Intermediate progress is best-effort.
                # Never wait for a UI-owned lock.
                try:
                    snapshot = dict(frame)

                    if not self._lock.acquire(blocking=False):
                        return

                    try:
                        if not job["finished"]:
                            job["frame"] = snapshot
                            job["updated"] = time.monotonic()
                    finally:
                        self._lock.release()
                except Exception:
                    pass

            def run():
                # Wait until job initialization releases its lock.
                # Otherwise the first progress frame may be lost.
                with self._lock:
                    pass

                result = None

                try:
                    result = execute(progress)
                except Exception:
                    result = None
                finally:
                    with self._lock:
                        job["result"] = result
                        job["finished"] = True
                        job["updated"] = time.monotonic()

            worker = threading.Thread(
                target=run,
                name="webtrade-ladder",
                daemon=False,
            )

            self._worker = worker

            try:
                worker.start()
            except Exception:
                self._jobs.pop(job_id, None)
                self._worker = None
                raise

            return job_id

    def snapshot(self, owner, job_id):
        with self._lock:
            job = self._jobs.get(job_id)

            if job is None or job["owner"] != owner:
                return None

            return {
                "total": job["total"],
                "frame": (
                    dict(job["frame"])
                    if job["frame"] is not None
                    else None
                ),
                "finished": job["finished"],
                "result": job["result"],
            }

    def close(self):
        with self._lock:
            self._closed = True
            worker = self._worker

        if worker is not None:
            worker.join()
