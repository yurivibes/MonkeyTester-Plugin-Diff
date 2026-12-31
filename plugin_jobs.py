"""Jobs of the MonkeyTester plugin API (PLUGIN_API.md, contract_version 1): start,
long-poll wait, cancel, per-job deadline watchdog, a bounded pool of concurrent
actions and retention of finished jobs. Split out of plugin_server.py, which
re-exports every name here.

Standard library only.
"""

from __future__ import annotations

import sys
import threading
import time
import traceback
import uuid
from collections import deque
from dataclasses import dataclass, field

import security
from plugin_actions import (Action, ActionError, ActionFailed, HttpError, JobCancelled,
                            JobTimeout, validate_params)

TERMINAL_STATES = {"passed", "failed", "timeout", "error", "cancelled"}
JOB_RETENTION_S = 15 * 60
MAX_RETAINED_JOBS = 500                   # finished jobs kept (oldest dropped first)
JOB_LOG_LINES = 500
MAX_WAIT_S = 60
MAX_CONCURRENT_JOBS = 4                   # comparisons are CPU-bound pure Python
MAX_TIMEOUT_MS = 60 * 60 * 1000


def now_ms() -> int:
    return int(time.time() * 1000)


# ───────────────────────────── jobs ─────────────────────────────


class JobContext:
    """Handed to an action. Gives it logging, the deadline and cancellation."""

    def __init__(self, job: "Job", manager: "JobManager"):
        self._job = job
        self._manager = manager
        self.deadline = time.monotonic() + job.timeout_ms / 1000.0
        self.cancel_event = threading.Event()
        self.started_monotonic = time.monotonic()

    @property
    def job_id(self) -> str:
        return self._job.id

    def log(self, line: str) -> None:
        self._manager.append_log(self._job, line)

    def remaining(self) -> float:
        return self.deadline - time.monotonic()

    def check(self) -> None:
        """Raise if the job was cancelled or ran out of time."""
        if self.cancel_event.is_set():
            raise JobCancelled()
        if self.remaining() <= 0:
            raise JobTimeout()


@dataclass
class Job:
    id: str
    device: str | None
    action: str
    params: dict
    timeout_ms: int
    state: str = "queued"
    started_ms: int | None = None
    finished_ms: int | None = None
    result: object = None
    error: dict | None = None
    log: deque = field(default_factory=lambda: deque(maxlen=JOB_LOG_LINES))
    ctx: JobContext | None = None
    created_monotonic: float = field(default_factory=time.monotonic)
    finished_monotonic: float | None = None  # retention counts from here (contract: >= 10 min)
    # Upload dirs this job's path params resolved to; deleted when it ends.
    uploads: list = field(default_factory=list)
    # The validated params handed to the action (path params as host paths).
    resolved: dict = field(default_factory=dict)

    def to_json(self):
        return {
            "id": self.id,
            "device": self.device,
            "action": self.action,
            "params": self.params,
            "state": self.state,
            "started_ms": self.started_ms,
            "finished_ms": self.finished_ms,
            "result": self.result,
            "error": self.error,
            "log": list(self.log),
        }


class JobManager:
    def __init__(self, plugin):
        self.plugin = plugin
        self._jobs: dict[str, Job] = {}
        self._cond = threading.Condition()
        self._slots = threading.BoundedSemaphore(MAX_CONCURRENT_JOBS)

    # -- bookkeeping ----------------------------------------------------
    def append_log(self, job: Job, line: str) -> None:
        with self._cond:
            job.log.append(line)

    def _set_state(self, job: Job, state: str, **changes) -> None:
        with self._cond:
            if job.state in TERMINAL_STATES:
                return
            job.state = state
            for k, v in changes.items():
                setattr(job, k, v)
            if state in TERMINAL_STATES:
                job.finished_ms = now_ms()
                job.finished_monotonic = time.monotonic()
            self._cond.notify_all()

    def _prune(self) -> None:
        cutoff = time.monotonic() - JOB_RETENTION_S
        done = sorted((j for j in self._jobs.values() if j.state in TERMINAL_STATES),
                      key=lambda j: j.finished_monotonic or j.created_monotonic)
        excess = len(done) - MAX_RETAINED_JOBS
        for i, j in enumerate(done):
            if (j.finished_monotonic or j.created_monotonic) < cutoff or i < excess:
                del self._jobs[j.id]

    # -- API ------------------------------------------------------------
    def find_action(self, name):
        """The action `name` names: exact match first, then case-insensitive
        (test steps are typed by people; the canonical names are uppercase)."""
        actions = self.plugin.actions()
        if name in actions:
            return actions[name]
        for key, action in actions.items():
            if key.lower() == name.lower():
                return action
        return None

    def start(self, body: dict) -> Job:
        if not isinstance(body, dict):
            raise HttpError(400, "bad_request", "body must be a JSON object")
        name = body.get("action")
        if not isinstance(name, str):
            raise HttpError(400, "bad_request", "missing 'action'")
        action = self.find_action(name)
        if action is None:
            known = ", ".join(sorted(self.plugin.actions()))
            raise HttpError(404, "unknown_action", f"unknown action {name!r} (actions: {known})")
        used = []

        def resolve(value):
            path = self.plugin.resolve_path(value)
            used.append(path)
            return path
        raw_params = body.get("params") or {}
        params = validate_params(action, raw_params, resolve)
        # The job echoes `upload:<id>` refs, not the host paths they resolved to.
        shown = {k: (raw_params[k] if action.params[k].type == "path" and raw_params.get(k)
                     else v) for k, v in params.items()}

        timeout_ms = body.get("timeout_ms")
        if timeout_ms is None:
            timeout_ms = action.default_timeout_ms
        if isinstance(timeout_ms, bool) or not isinstance(timeout_ms, int) or timeout_ms <= 0:
            raise HttpError(400, "bad_request", "timeout_ms must be a positive integer")
        if timeout_ms > MAX_TIMEOUT_MS:
            raise HttpError(400, "bad_request", f"timeout_ms must be at most {MAX_TIMEOUT_MS}")

        device = body.get("device")
        if device is not None and not isinstance(device, str):
            raise HttpError(400, "bad_request", "device must be a string")
        if device:
            # This plugin has no devices; the contract lets `device` be omitted.
            raise HttpError(404, "unknown_device",
                            f"{self.plugin.name} has no devices; omit 'device'")

        job = Job(id="j-" + uuid.uuid4().hex[:12], device=None, action=action.name,
                  params=shown, timeout_ms=timeout_ms, uploads=used)
        job.resolved = params
        with self._cond:
            self._prune()
            self._jobs[job.id] = job
        job.ctx = JobContext(job, self)
        threading.Thread(target=self._run, args=(job, action), daemon=True,
                         name=f"job-{job.id}").start()
        threading.Thread(target=self._watchdog, args=(job,), daemon=True).start()
        return job

    def _watchdog(self, job: Job) -> None:
        # Ends the job on time even if the action is stuck in a slow loop.
        while job.state not in TERMINAL_STATES:
            left = job.ctx.remaining()
            if left <= 0:
                job.ctx.cancel_event.set()
                self.append_log(job, f"timeout after {job.timeout_ms} ms")
                self._set_state(job, "timeout", error={
                    "code": "timeout", "message": f"no result within {job.timeout_ms} ms"})
                return
            with self._cond:
                self._cond.wait(min(left, 1.0))

    def _acquire_slot(self, job: Job) -> bool:
        while True:
            if job.ctx.cancel_event.is_set() or job.ctx.remaining() <= 0:
                return False
            if self._slots.acquire(timeout=0.2):
                return True

    def _run(self, job: Job, action: Action) -> None:
        try:
            if not self._acquire_slot(job):
                return  # cancelled or timed out while queued; state set elsewhere
            try:
                self._set_state(job, "running", started_ms=now_ms())
                self._run_action(job, action)
            finally:
                self._slots.release()
        finally:
            # The plugin keeps nothing between jobs: the job's uploads go now.
            self.plugin.release_uploads(job.uploads)

    def _run_action(self, job: Job, action: Action) -> None:
        try:
            result = action.run(job.ctx, dict(job.resolved))
            self._set_state(job, "passed", result=result if result is not None else {})
        except ActionFailed as e:
            self.append_log(job, f"FAILED: {e}")
            self._set_state(job, "failed", result=e.result,
                            error={"code": e.code, "message": str(e)})
        except ActionError as e:
            self.append_log(job, f"ERROR: {e}")
            self._set_state(job, "error", result=e.result,
                            error={"code": e.code, "message": str(e)})
        except JobTimeout:
            self._set_state(job, "timeout", error={
                "code": "timeout", "message": f"no result within {job.timeout_ms} ms"})
        except JobCancelled:
            self._set_state(job, "cancelled", error={"code": "cancelled", "message": "cancelled"})
        except Exception as e:  # noqa: BLE001 - plugin bug, report not crash
            # The traceback goes to the plugin's own log, never to API clients.
            print(f"job {job.id} ({job.action}) crashed:", file=sys.stderr, flush=True)
            traceback.print_exc()
            self.append_log(job, "internal plugin error (details in the plugin's log)")
            self._set_state(job, "error", error={
                "code": "internal",
                "message": f"internal plugin error ({type(e).__name__}); see the plugin's log"})

    def get(self, job_id: str, wait_s: float = 0.0) -> Job:
        if not security.is_job_id(job_id):
            raise HttpError(404, "not_found", "unknown job (ids look like j-<12 hex>)")
        end = time.monotonic() + max(0.0, min(wait_s, MAX_WAIT_S))
        with self._cond:
            job = self._jobs.get(job_id)
            if job is None:
                raise HttpError(404, "not_found", f"unknown job {job_id!r}")
            while job.state not in TERMINAL_STATES:
                left = end - time.monotonic()
                if left <= 0:
                    break
                self._cond.wait(left)
            return job

    def cancel(self, job_id: str) -> Job:
        if not security.is_job_id(job_id):
            raise HttpError(404, "not_found", "unknown job (ids look like j-<12 hex>)")
        with self._cond:
            job = self._jobs.get(job_id)
            if job is None:
                raise HttpError(404, "not_found", f"unknown job {job_id!r}")
        if job.state not in TERMINAL_STATES:
            job.ctx.cancel_event.set()
            self.append_log(job, "cancel requested")
            if job.state == "queued":
                self._set_state(job, "cancelled",
                                error={"code": "cancelled", "message": "cancelled"})
            # A running action notices the event at its next ctx.check(); give it a
            # moment, then end the job regardless so callers aren't left waiting.
            self.get(job_id, 2.0)
            self._set_state(job, "cancelled", error={"code": "cancelled", "message": "cancelled"})
        return job
