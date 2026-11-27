#!/usr/bin/env python
"""End-to-end demo for a running ResearchFlow deployment.

Walks the whole surface against a live server: health, skill registry,
idempotent task creation, document ingestion into the hybrid index, a real
research run streamed over SSE (including a reconnect with Last-Event-ID),
cancellation, and cleanup.

    # inside the container, nothing to install on the host
    docker compose -f docker-compose.researchflow.yml exec app python scripts/demo_e2e.py --yes

    # free steps only -- no model or search calls at all
    docker compose -f docker-compose.researchflow.yml exec app python scripts/demo_e2e.py --no-paid

--no-paid performs no research: the one task it has to create (the idempotency
contract needs two real POSTs) is cancelled immediately, so at most a fraction of
a cent of routing can have run. Everything else calls real paid APIs and needs
--yes (or an interactive confirmation). Exits non-zero on the first failure.
"""
import argparse
import json
import os
import sys
import time
import uuid
from dataclasses import dataclass, field
from typing import Any

import httpx

DEFAULT_QUERY = "What is a Redis Stream and when would you use it instead of Pub/Sub?"
DOCUMENT = """# ResearchFlow demo note

ResearchFlow routes each request to a workflow: ReAct for focused questions and
Plan-and-Execute for broad ones. Evidence comes from a hybrid index that fuses a
dense vector search with a BM25 sparse search using reciprocal rank fusion.
Every tool call is audited with the skill that owns the tool.
"""


class DemoError(RuntimeError):
    """A step did not do what the API contract says it should."""


@dataclass
class Result:
    name: str
    status: str  # PASS | FAIL | SKIP
    seconds: float
    note: str = ""


@dataclass
class Demo:
    client: httpx.Client
    args: argparse.Namespace
    results: list[Result] = field(default_factory=list)
    costs: list[float] = field(default_factory=list)
    events: list[tuple[str, str]] = field(default_factory=list)  # (event, raw data) for failure reports

    # ------------------------------------------------------------------ plumbing

    def step(self, name: str, func, *, paid: bool = False) -> Any:
        if paid and self.args.no_paid:
            self.results.append(Result(name, "SKIP", 0.0, "--no-paid"))
            print(f"  SKIP  {name}")
            return None
        started = time.monotonic()
        try:
            value, note = func()
        except Exception as exc:
            elapsed = time.monotonic() - started
            self.results.append(Result(name, "FAIL", elapsed, f"{type(exc).__name__}: {exc}"))
            print(f"  FAIL  {name}  ({elapsed:.1f}s)")
            raise
        elapsed = time.monotonic() - started
        self.results.append(Result(name, "PASS", elapsed, note))
        print(f"  PASS  {name}  ({elapsed:.1f}s){'  ' + note if note else ''}")
        return value

    def get(self, path: str, **kwargs: Any) -> httpx.Response:
        return self._check(self.client.get(path, **kwargs))

    def post(self, path: str, **kwargs: Any) -> httpx.Response:
        return self._check(self.client.post(path, **kwargs))

    def delete(self, path: str, **kwargs: Any) -> httpx.Response:
        return self._check(self.client.delete(path, **kwargs))

    @staticmethod
    def _check(response: httpx.Response) -> httpx.Response:
        if response.status_code >= 400:
            raise DemoError(_describe(response))
        return response

    # ------------------------------------------------------------------ free steps

    def health(self) -> None:
        self.step("GET /health/live", lambda: (self.get("/health/live").json(), ""))

        def ready() -> tuple[dict[str, Any], str]:
            deadline = time.monotonic() + self.args.ready_timeout
            while True:
                response = self.client.get("/health/ready")
                body = response.json()
                if response.status_code == 200:
                    return body, ", ".join(f"{k}={v}" for k, v in body.get("checks", {}).items())
                if time.monotonic() > deadline:
                    raise DemoError(f"not ready after {self.args.ready_timeout}s: {body}")
                time.sleep(2)

        self.step("GET /health/ready", ready)

    def skills(self) -> None:
        def run() -> tuple[list[dict], str]:
            skills = self.get("/api/v1/skills").json()["skills"]
            if not skills:
                raise DemoError("the skill registry is empty")
            for skill in skills:
                flag = "enabled" if skill["enabled"] else "disabled"
                print(
                    f"        {skill['name']:<16} {skill['provider']:<8} {skill['risk_level']:<20} "
                    f"{len(skill['tools'])} tool(s)  [{flag}]"
                )
            mcp = [s for s in skills if s["provider"] == "mcp" and not s["tools"]]
            note = "no MCP tools discovered (GITHUB_PERSONAL_ACCESS_TOKEN unset?)" if mcp else ""
            return skills, note

        self.step("GET /api/v1/skills", run)

    def cache_baseline(self) -> dict[str, Any]:
        return self.step(
            "GET /api/v1/cache/stats",
            lambda: (self.get("/api/v1/cache/stats").json(), ""),
        )

    def create_task_idempotently(self) -> dict[str, str]:
        """Creates the run used by the later steps and proves the idempotency contract.

        The contract needs two real POSTs, and a created task starts executing, so
        in --no-paid mode the task is cancelled as soon as the assertions pass.
        """
        key = uuid.uuid4().hex
        body = {"query": self.args.query, "workflow_type": self.args.workflow, "sources": self.args.sources}

        def run() -> tuple[dict[str, str], str]:
            first = self.post("/api/v1/tasks", json=body, headers={"Idempotency-Key": key}).json()
            again = self.post("/api/v1/tasks", json=body, headers={"Idempotency-Key": key}).json()
            if again["task_id"] != first["task_id"] or again["run_id"] != first["run_id"]:
                raise DemoError(f"replay created a second task: {first['task_id']} vs {again['task_id']}")
            conflict = self.client.post(
                "/api/v1/tasks", json={**body, "query": body["query"] + " (different)"}, headers={"Idempotency-Key": key}
            )
            if conflict.status_code != 422:
                raise DemoError(f"same key + different body should be 422, got {conflict.status_code}")
            if self.args.no_paid:
                # Creating a task starts a real run; stop it before it spends anything.
                self.post(f"/api/v1/tasks/{first['task_id']}/cancel")
                return first, f"task {first['task_id']} (cancelled: --no-paid)"
            return first, f"task {first['task_id']}"

        return self.step("POST /api/v1/tasks (idempotency)", run)

    # ------------------------------------------------------------------ paid steps

    def ingest_document(self) -> str | None:
        def run() -> tuple[str, str]:
            accepted = self.post(
                "/api/v1/documents",
                files={"file": ("researchflow-demo.md", DOCUMENT.encode("utf-8"), "text/markdown")},
            ).json()
            document_id = accepted["document_id"]
            deadline = time.monotonic() + 120
            while True:
                document = self.get(f"/api/v1/documents/{document_id}").json()
                # index_status is indexing -> active | failed (documents.py); the
                # upload response's own "status" field uses different words.
                status = document.get("index_status")
                if status == "active":
                    chunks = document.get("chunk_count") or 0
                    if chunks < 1:
                        raise DemoError(f"indexed with {chunks} chunks")
                    return document_id, f"{chunks} chunk(s)"
                if status == "failed":
                    raise DemoError(f"indexing failed: {document.get('error')}")
                if time.monotonic() > deadline:
                    raise DemoError(f"still {status} after 120s")
                time.sleep(1)

        return self.step("POST /api/v1/documents (index)", run, paid=True)

    def stream_events(self, task_id: str) -> None:
        """Follows the run, drops the connection once, and resumes with Last-Event-ID."""

        def run() -> tuple[int, str]:
            seen, last_id, terminal = self._consume(task_id, None, stop_after=self.args.reconnect_after)
            if not seen:
                raise DemoError("no events received")
            if seen[0][0] != "task.snapshot":
                raise DemoError(f"first event should be task.snapshot, got {seen[0][0]}")
            note = ""
            if not terminal:
                if last_id is None:
                    raise DemoError("no event id to resume from")
                resumed, _, _ = self._consume(task_id, last_id, stop_after=None)
                if not resumed or resumed[0][0] != "task.snapshot":
                    raise DemoError("resumed stream did not start with a snapshot")
                snapshot = json.loads(resumed[0][1])
                if snapshot.get("events_truncated"):
                    raise DemoError("the retention window had already dropped our cursor")
                seen += resumed
                note = f"resumed from {last_id}, {len(resumed)} more event(s)"
            self.events = seen
            return len(seen), note or f"{len(seen)} event(s)"

        self.step("GET /api/v1/tasks/{id}/events (SSE + reconnect)", run, paid=True)

    def _consume(
        self, task_id: str, last_event_id: str | None, stop_after: int | None
    ) -> tuple[list[tuple[str, str]], str | None, bool]:
        headers = {"Last-Event-ID": last_event_id} if last_event_id else {}
        seen: list[tuple[str, str]] = []
        last_id = last_event_id
        deadline = time.monotonic() + self.args.timeout
        with self.client.stream("GET", f"/api/v1/tasks/{task_id}/events", headers=headers, timeout=None) as response:
            self._check(response)
            for event, data, event_id in _iter_sse(response.iter_lines()):
                if event_id:
                    last_id = event_id
                seen.append((event, data))
                print(f"        {event:<20} {data[:90]}")
                if event.startswith("task.") and event != "task.snapshot" and event != "task.queued":
                    if event in ("task.completed", "task.failed", "task.cancelled"):
                        return seen, last_id, True
                if stop_after is not None and len(seen) >= stop_after:
                    return seen, last_id, False
                if time.monotonic() > deadline:
                    raise DemoError(f"no terminal event within {self.args.timeout}s")
        return seen, last_id, False

    def report(self, task_id: str) -> None:
        def run() -> tuple[dict[str, Any], str]:
            task = self.get(f"/api/v1/tasks/{task_id}").json()
            if task["status"] != "succeeded":
                raise DemoError(f"status {task['status']}: {task.get('error')}")
            report = task.get("report") or {}
            if not (report.get("content") or "").strip():
                raise DemoError("succeeded with an empty report")
            if task.get("cost_usd"):
                self.costs.append(float(task["cost_usd"]))
            print(f"        workflow={task['workflow_type']}  route={task.get('route_reason')}")
            print(f"        sources={len(report.get('source_urls') or [])}  cost=${task.get('cost_usd') or 0:.4f}")
            for step in task.get("steps", []):
                print(f"        {step['node']:<16} {step['status']:<10} {(step.get('summary') or '')[:60]}")
            head = report["content"].strip().splitlines()[0][:70]
            return task, f"{len(report['content'])} chars, starts with {head!r}"

        self.step("GET /api/v1/tasks/{id} (report)", run, paid=True)

    def cancel(self) -> None:
        def run() -> tuple[str, str]:
            created = self.post(
                "/api/v1/tasks", json={"query": "A task created only to be cancelled.", "workflow_type": "react"}
            ).json()
            self.post(f"/api/v1/tasks/{created['task_id']}/cancel")
            deadline = time.monotonic() + 120
            while True:
                task = self.get(f"/api/v1/tasks/{created['task_id']}").json()
                if task["status"] in ("cancelled", "succeeded", "failed"):
                    # Cancellation races a fast run; any terminal state proves the path works.
                    return task["status"], f"terminal state {task['status']}"
                if time.monotonic() > deadline:
                    raise DemoError("cancellation did not reach a terminal state in 120s")
                time.sleep(1)

        self.step("POST /api/v1/tasks/{id}/cancel", run, paid=True)

    def cleanup(self, document_id: str | None) -> None:
        if document_id is None:
            return

        def run() -> tuple[None, str]:
            response = self.delete(f"/api/v1/documents/{document_id}")
            if response.status_code != 204:
                raise DemoError(f"expected 204, got {response.status_code}")
            return None, ""

        self.step("DELETE /api/v1/documents/{id}", run, paid=True)

    def cache_delta(self, baseline: dict[str, Any]) -> None:
        def run() -> tuple[dict[str, Any], str]:
            after = self.get("/api/v1/cache/stats").json()
            before_counters = baseline.get("counters", {})
            rates = after.get("hit_rates", {})
            changed = [
                f"{kind}: {before_counters.get(kind, {}).get('hit', 0)} -> {after['counters'].get(kind, {}).get('hit', 0)} hits"
                for kind in ("llm", "tool", "retrieval")
            ]
            # hit_rate is None until a cache has been looked up at all.
            shown = {kind: (round(rate, 2) if rate is not None else "n/a") for kind, rate in rates.items()}
            return after, "; ".join(changed) + f"  rates={shown}"

        self.step("GET /api/v1/cache/stats (delta)", run)


# ---------------------------------------------------------------------- helpers


def _iter_sse(lines):
    """Yield (event, data, id) per SSE block. `data` may span several lines."""
    event, data, event_id = "message", [], None
    for line in lines:
        if line == "":
            if data or event != "message":
                yield event, "\n".join(data), event_id
            event, data, event_id = "message", [], None
            continue
        field, _, value = line.partition(":")
        value = value[1:] if value.startswith(" ") else value
        if field == "event":
            event = value
        elif field == "data":
            data.append(value)
        elif field == "id":
            event_id = value
    if data:
        yield event, "\n".join(data), event_id


def _describe(response: httpx.Response) -> str:
    request_id = response.headers.get("X-Request-ID", "-")
    try:
        body = response.json()
        error = body.get("error", body)
        detail = f"{error.get('code', '?')}: {error.get('message', body)}" if isinstance(error, dict) else str(body)
    except ValueError:
        detail = response.text[:300]
    return f"{response.request.method} {response.request.url.path} -> {response.status_code} [{request_id}] {detail}"


def resolve_api_key(explicit: str | None) -> str:
    if explicit:
        return explicit
    key = os.environ.get("RF_API_KEY")
    if not key:
        try:  # host runs: pick it up from .env like the app does
            from dotenv import load_dotenv

            load_dotenv()
            key = os.environ.get("RF_API_KEY")
        except ImportError:
            pass
    if not key:
        raise SystemExit("RF_API_KEY is not set; pass --api-key or run inside the app container")
    return key


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--base-url", default=os.environ.get("RF_DEMO_URL", "http://127.0.0.1:8000"))
    parser.add_argument("--api-key", default=None, help="defaults to RF_API_KEY from the environment or .env")
    parser.add_argument("--query", default=DEFAULT_QUERY)
    parser.add_argument("--workflow", choices=["auto", "react", "plan_execute"], default="react")
    parser.add_argument("--sources", nargs="+", choices=["web", "local"], default=["web", "local"])
    parser.add_argument("--timeout", type=float, default=600.0, help="per-stream cap; matches MAX_RUN_SECONDS")
    parser.add_argument("--ready-timeout", type=float, default=120.0)
    parser.add_argument("--reconnect-after", type=int, default=4, help="events to read before dropping the stream")
    parser.add_argument("--no-paid", action="store_true", help="skip research; cancel the idempotency probe task at once")
    parser.add_argument("--with-cache-demo", action="store_true", help="re-read cache stats at the end")
    parser.add_argument("--yes", action="store_true", help="do not ask before the paid steps")
    return parser.parse_args(argv)


def confirm(args: argparse.Namespace) -> None:
    if args.no_paid or args.yes:
        return
    print("\nThe next steps call real paid APIs:")
    for name in ("FAST_LLM", "SMART_LLM", "STRATEGIC_LLM", "EMBEDDING", "RETRIEVER"):
        print(f"  {name:<16} {os.environ.get(name, '(server default)')}")
    print("  bounded by      " + ", ".join(
        f"{name}={os.environ.get(name, 'default')}"
        for name in ("MAX_REACT_ITERATIONS", "MAX_TOOL_CALLS", "MAX_PLAN_STEPS", "MAX_RUN_SECONDS")
    ))
    if input("\nContinue? [y/N] ").strip().lower() not in ("y", "yes"):
        raise SystemExit("aborted; use --no-paid for the free steps only")


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    api_key = resolve_api_key(args.api_key)
    client = httpx.Client(
        base_url=args.base_url, headers={"Authorization": f"Bearer {api_key}"}, timeout=30.0, follow_redirects=False
    )
    demo = Demo(client=client, args=args)
    document_id = None
    print(f"ResearchFlow demo against {args.base_url}\n")
    try:
        demo.health()
        demo.skills()
        baseline = demo.cache_baseline()
        confirm(args)
        created = demo.create_task_idempotently()
        document_id = demo.ingest_document()
        if not args.no_paid:
            demo.stream_events(created["task_id"])
            demo.report(created["task_id"])
            demo.cancel()
        demo.cleanup(document_id)
        if args.with_cache_demo:
            demo.cache_delta(baseline)
        failed = False
    except Exception as exc:
        failed = True
        print(f"\n{type(exc).__name__}: {exc}")
        if demo.events:
            print("\nlast events:")
            for event, data in demo.events[-10:]:
                print(f"  {event:<20} {data[:100]}")
        print("\nServer logs: docker compose -f docker-compose.researchflow.yml logs app --tail=50")
    finally:
        client.close()

    print("\n" + "-" * 72)
    for result in demo.results:
        print(f"{result.status:<5} {result.seconds:>6.1f}s  {result.name}" + (f"  -- {result.note}" if result.note else ""))
    if demo.costs:
        print(f"\ntotal reported cost: ${sum(demo.costs):.4f}")
    return 1 if failed or any(r.status == "FAIL" for r in demo.results) else 0


if __name__ == "__main__":
    sys.exit(main())
