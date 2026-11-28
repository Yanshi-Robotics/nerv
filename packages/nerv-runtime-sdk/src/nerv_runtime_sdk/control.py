"""One writer, revocable execution generations and nonblocking supervision."""
from __future__ import annotations

import threading
import time
import uuid


class StopFlag:
    def __init__(self):
        self._ev = threading.Event()

    def request(self):
        self._ev.set()

    def clear(self):
        self._ev.clear()

    def is_set(self):
        return self._ev.is_set()


class DispatchAuthority:
    def __init__(self):
        self._lock = threading.RLock()
        self._generation = 0
        self.enabled = False
        self.held = False
        self._receipts = {}

    def enable(self, enabled: bool):
        with self._lock:
            if self.held and enabled:
                raise RuntimeError("emergency stop is latched")
            self._generation += 1
            self.enabled = enabled

    def token(self) -> int:
        with self._lock:
            if not self.enabled or self.held:
                raise RuntimeError("runtime is not enabled")
            self._receipts.setdefault(self._generation, {"accepted": 0, "rejected": 0})
            return self._generation

    def receipt(self, token):
        with self._lock:
            return dict(self._receipts.get(token, {}))

    def write(self, token: int, operation):
        with self._lock:
            if token != self._generation or not self.enabled or self.held:
                self._receipts.setdefault(token, {"accepted": 0, "rejected": 0})["rejected"] += 1
                raise InterruptedError("execution no longer owns actuator dispatch")
            result = operation()
            receipt = self._receipts.setdefault(token, {"accepted": 0, "rejected": 0})
            receipt["accepted"] += 1
            receipt["last_dispatch_monotonic"] = time.monotonic()
            return result

    def revoke(self, *, hold: bool = False):
        with self._lock:
            self._receipts.setdefault(self._generation, {"accepted": 0, "rejected": 0})["revoked_monotonic"] = time.monotonic()
            self._generation += 1
            if hold:
                self.held = True
                self.enabled = False

    def release(self):
        with self._lock:
            self._generation += 1
            self.held = False
            self.enabled = False


class ManagedExecutions:
    def __init__(self, dispatch: DispatchAuthority, *, supervision_timeout_s: float,
                 cancel_timeout_s: float, poll_s: float):
        if min(supervision_timeout_s, cancel_timeout_s, poll_s) <= 0:
            raise ValueError("execution deadlines must be positive")
        self.dispatch = dispatch
        self.supervision_timeout_s = supervision_timeout_s
        self.cancel_timeout_s = cancel_timeout_s
        self.poll_s = poll_s
        self._lock = threading.RLock()
        self._stop = threading.Event()
        self._worker = None
        self._last_supervision = time.monotonic()
        self._state: dict = {"state": "idle", "running": False}
        self.on_stop = lambda: None
        # Independent finalizer lock strictly ordered BEFORE self._lock (R1 -> R2)
        # so hardware/ROS on_stop() I/O never holds self._lock and cannot ABBA with
        # runtime frame/IO locks or stall status()/supervise() probes.
        self._finalizer_lock = threading.RLock()
        self._stop_applied = True
        self._finalize_done = threading.Event()
        self._finalize_done.set()
        self._finalize_error: Exception | None = None

    def _run_finalizer(self, finalize_done: threading.Event) -> Exception | None:
        error: Exception | None = None
        try:
            with self._finalizer_lock:
                self.on_stop()
        except Exception as exc:
            error = exc
            with self._lock:
                self._finalize_error = exc
        finally:
            finalize_done.set()
        return error

    def supervise(self):
        with self._lock:
            self._last_supervision = time.monotonic()

    def status(self):
        with self._lock:
            return {**self._state, "running": bool(self._worker and self._worker.is_alive()),
                    "dispatch": self.dispatch.receipt(self._state.get("dispatch_generation"))}

    def start(self, name: str, operation, expected_token=None):
        with self._finalizer_lock, self._lock:
            if self._worker and self._worker.is_alive():
                raise RuntimeError("another execution is still running")
            token = self.dispatch.token()
            if expected_token is not None and token != expected_token:
                raise InterruptedError("execution was cancelled during preparation")
            self._stop_applied = False
            self._finalize_error = None
            finalize_done = threading.Event()
            self._finalize_done = finalize_done
            self._stop = threading.Event()
            stop = self._stop
            run_id = uuid.uuid4().hex
            self._state = {"execution_id": run_id, "name": name, "state": "running",
                           "started_at": time.time(), "running": True, "dispatch_generation": token}
            self._last_supervision = time.monotonic()

            def run():
                result, state = {}, "stopped"
                try:
                    result = operation(token, stop)
                    state = "stopped" if stop.is_set() else "finished"
                except InterruptedError:
                    state = "stopped"
                except Exception as error:
                    result = {"error": f"{type(error).__name__}: {error}"}
                    state = "failed"
                finally:
                    with self._lock:
                        self.dispatch.revoke()
                        stop.set()
                        should_finalize = (
                            self._state.get("execution_id") == run_id and not self._stop_applied
                        )
                        if should_finalize:
                            self._stop_applied = True
                    stop_error: Exception | None = None
                    if should_finalize:
                        stop_error = self._run_finalizer(finalize_done)
                    else:
                        finalize_done.wait(self.cancel_timeout_s)
                    with self._lock:
                        recorded_err = stop_error or (
                            self._finalize_error if self._state.get("execution_id") == run_id else None
                        )
                        if recorded_err is not None:
                            result = {"error": f"stop acknowledgement failed: {type(recorded_err).__name__}"}
                            state = "failed"
                        if self._state.get("execution_id") == run_id:
                            self._state.update(state=state, result=result, ended_at=time.time(), running=False)

            self._worker = threading.Thread(target=run, name=f"runtime-{run_id}", daemon=True)
            worker = self._worker
            worker.start()

            def watchdog():
                while worker.is_alive() and not stop.wait(self.poll_s):
                    with self._lock:
                        last_sup = self._last_supervision
                    if time.monotonic() - last_sup > self.supervision_timeout_s:
                        try:
                            self.cancel(run_id, "supervision_lost")
                        except ValueError:
                            pass  # Superseded by a newer execution or already ended.
                        return

            threading.Thread(target=watchdog, name=f"watchdog-{run_id}", daemon=True).start()
            return self.status()

    def cancel(self, execution_id: str = "", reason: str = "cancelled"):
        with self._lock:
            if execution_id and execution_id != self._state.get("execution_id"):
                raise ValueError("execution id does not match current runtime")
            self._stop.set()
            self._state["stop_reason"] = reason
            worker = self._worker
            run_id = self._state.get("execution_id")
            # Revoke actuator dispatch atomically before releasing _lock so zero
            # further motor writes can succeed while on_stop() runs outside _lock.
            self.dispatch.revoke()
            should_finalize = not self._stop_applied
            if should_finalize:
                self._stop_applied = True
            finalize_done = self._finalize_done
            receipt = dict(self._state)
        if should_finalize:
            err = self._run_finalizer(finalize_done)
            if err is not None:
                raise err
        else:
            finalize_done.wait(self.cancel_timeout_s)
        if worker and worker is not threading.current_thread():
            worker.join(self.cancel_timeout_s)
        current = self.status()
        return {**(current if current.get("execution_id") == run_id else receipt), "dispatch_stopped": True}

    def wait(self, execution_id: str, seconds: float):
        if seconds < 0 or seconds > self.supervision_timeout_s:
            raise ValueError("wait exceeds supervision deadline")
        if execution_id != self._state.get("execution_id"):
            raise ValueError("unknown execution")
        if self._worker:
            self._worker.join(seconds)
        return self.status()
