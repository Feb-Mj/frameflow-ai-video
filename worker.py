"""Persistent, idempotent job loop. No third-party dependencies.

The worker receives callbacks so it can run against the real SQLite store in
server.py or against an isolated test harness. A `submitting` row without a
provider task id always becomes `unknown_submit` on restart: never auto-resubmit.
"""
import threading
import time
try:
    from providers.base import PreSubmitError, redact_secret_text
except ImportError:
    PreSubmitError = ValueError

    def redact_secret_text(message):
        return str(message)[:300]


class Worker:
    def __init__(self, load_jobs, update_job, provider_for, on_completed=None,
                 on_failed=None, interval=1.0):
        self.load_jobs = load_jobs
        self.update_job = update_job
        self.provider_for = provider_for
        self.on_completed = on_completed
        self.on_failed = on_failed
        self.interval = interval
        self.stop_event = threading.Event()
        self.thread = None
        self._poll_state = {}
        self._recover()

    def _recover(self):
        for job in self.load_jobs(["submitting"]):
            if not job.get("provider_task_id"):
                job["status"] = "unknown_submit"
                job["error"] = "提交中断且未取得服务端任务 ID，禁止自动重提"
                self.update_job(job)

    def _schedule_poll(self, job_id):
        entry = self._poll_state.get(job_id, {"count": 0, "next_at": 0.0})
        count = entry["count"] + 1
        delay = min(15.0, 2.5 * (1.5 ** min(count - 1, 5)))
        self._poll_state[job_id] = {"count": count, "next_at": time.monotonic() + delay}

    def step(self, respect_backoff=False):
        jobs = self.load_jobs(["queued", "submitting", "running"])
        now_ts = time.monotonic()
        for job in jobs:
            if job.get("status") == "queued":
                self._submit(job)
            elif job.get("status") == "running":
                if respect_backoff:
                    next_at = self._poll_state.get(job["id"], {}).get("next_at", 0.0)
                    if now_ts < next_at:
                        continue
                self._poll(job)

    def _submit(self, job):
        job["status"] = "submitting"
        job["attempts"] = int(job.get("attempts") or 0) + 1
        job["updated_at"] = time.strftime("%Y-%m-%d %H:%M:%S")
        self.update_job(job)
        try:
            provider = self.provider_for(job)
            result = provider.submit(job, job.get("request_id") or job["id"])
        except PreSubmitError as error:
            job["status"] = "failed"
            job["error"] = f"提交前校验失败：{redact_secret_text(str(error))[:300]}"
            job["cost_status"] = "confirmed"
            job["actual_cost_cents"] = 0
            if self.on_failed:
                self.on_failed(job)
            self.update_job(job)
            return
        except Exception as error:
            job["status"] = "unknown_submit"
            job["error"] = f"提交异常，需人工核实：{redact_secret_text(str(error))[:300]}"
            job["cost_status"] = "unknown"
            self.update_job(job)
            return
        self._apply(job, result)

    def _poll(self, job):
        try:
            provider = self.provider_for(job)
            result = provider.poll(job.get("provider_task_id"), job)
        except Exception as error:
            job["error"] = f"轮询失败：{redact_secret_text(str(error))[:300]}"
            self._schedule_poll(job["id"])
            self.update_job(job)
            return
        self._apply(job, result)

    def _apply(self, job, result):
        status = result.get("status")
        job["updated_at"] = time.strftime("%Y-%m-%d %H:%M:%S")
        if status == "running":
            job["status"] = "running"
            job["provider_task_id"] = str(result.get("task_id") or job.get("provider_task_id") or "")
            if not job["provider_task_id"]:
                job["status"] = "unknown_submit"
                job["error"] = "供应商未返回任务 ID，禁止自动重提"
            else:
                self._schedule_poll(job["id"])
            self.update_job(job)
            return
        self._poll_state.pop(job["id"], None)
        if status == "completed":
            job["status"] = "completed"
            job["provider_task_id"] = job.get("provider_task_id") or ""
            if result.get("actual_cost_cents") is not None:
                job["actual_cost_cents"] = int(result["actual_cost_cents"])
                job["cost_status"] = result.get("cost_status", "confirmed")
            else:
                job["cost_status"] = result.get("cost_status", "unknown")
            if result.get("text") is not None:
                job["result_text"] = result["text"]
            if self.on_completed and (result.get("content") is not None or result.get("text") is not None):
                try:
                    # The callback may have attached a newly ingested asset. Persist
                    # that updated job, never the stale pre-callback dictionary.
                    updated = self.on_completed(job, result)
                    if isinstance(updated, dict):
                        job = updated
                except Exception as error:
                    job["status"] = "failed"
                    job["error"] = f"结果入库失败：{redact_secret_text(str(error))[:300]}"
                    if self.on_failed:
                        self.on_failed(job)
            self.update_job(job)
            return
        if status == "cancelled":
            job["status"] = "cancelled"
            self.update_job(job)
            return
        job["status"] = "failed"
        job["error"] = redact_secret_text(str(result.get("error", "供应商执行失败")))[:2000]
        if self.on_failed:
            self.on_failed(job)
        self.update_job(job)

    def start(self):
        if self.thread and self.thread.is_alive():
            return
        self.stop_event.clear()

        def loop():
            while not self.stop_event.wait(self.interval):
                try:
                    self.step(respect_backoff=True)
                except Exception as error:
                    print("worker loop error:", error, flush=True)

        self.thread = threading.Thread(target=loop, daemon=True, name="frameflow-worker")
        self.thread.start()

    def stop(self):
        self.stop_event.set()
        if self.thread:
            self.thread.join(timeout=3)
            self.thread = None
