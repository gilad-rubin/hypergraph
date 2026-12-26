# Run Durable Work

Accept work now, run it in a worker, and let it survive a crash or a restart. The request is saved before anything executes, so a process that dies loses no accepted work.

Use this when a run outlives the request that started it, or waits for a person. For a run that lives and dies with one process, [background handles](control-background-execution.md) are simpler.

## Install

```bash
uv add "hypergraph-py[checkpoint]"
# or
pip install "hypergraph-py[checkpoint]"
```

The `checkpoint` extra brings the SQLite driver. The import name is `hypergraph`.

{% hint style="warning" %}
**One SQLite Run Home file serves one machine.** Several processes on that machine may share the file. Do not put it on a network drive or share it between servers. A Postgres Run Home for several servers is on the [roadmap](../07-design/roadmap.md); it does not exist yet.
{% endhint %}

## Define the graph

An ordinary graph. This one stops to ask a person before it publishes:

```python
from dataclasses import dataclass
from typing import ClassVar

from hypergraph import Graph, interrupt, node

@dataclass(frozen=True)
class Confirm:
    answer_type: ClassVar[object] = bool
    prompt: str
    options: tuple[str, ...] | None = None
    evidence: tuple[object, ...] = ()

@node(output_name="draft")
def write_draft(topic: str) -> str:
    return f"A post about {topic}"

@interrupt(answer_name="approved")
def review(draft: str) -> Confirm:
    return Confirm(prompt="Publish this draft?", evidence=(draft,))

@node(output_name="published")
def publish(draft: str, approved: bool) -> str:
    return draft if approved else "not published"

post = Graph([write_draft, review, publish], name="post")
```

## Submit

`HostRuntime` opens the Run Home (the SQLite file), serves the graph and keeps one worker running in this process:

```python
from hypergraph import HostRuntime

runtime = HostRuntime(
    "./data/runs.db",
    deployment_version="2026.12.1",
    worker_id="web-1",
)
host = await runtime.serving(post)

receipt = await host.submit(post, {"topic": "durable work"}, workflow_id="post-42")
```

`deployment_version` names the code this process runs. Change it when older unfinished work must not run on the new code.

The first `serving()` opens the file, and creates or upgrades it when needed, without blocking the event loop. To do that at startup, before you have a graph to serve, await `open()`. It starts no worker:

```python
client = await runtime.open()
```

`submit()` returns once the request is saved, not once it has run. Submitting the same `workflow_id` with the same inputs while the run is unfinished returns the same receipt with `duplicate=True`, so a retried web request is safe.

## Follow

```python
client = runtime.client

view = await client.follow(receipt.run_ref, until="resting", deadline=30)
print(view.status, view.waiting)
```

`until="resting"` returns when the run finishes **or** starts waiting for a person. The default, `until="settled"`, waits until it is over. `deadline` is in seconds and raises `FollowDeadlineExpired` when it passes; the run itself carries on. To show each step as it happens, use [`client.watch()`](../06-api-reference/host.md#inspecting-and-watching).

## Answer a pause

The question is stored with the run, so another process can read it and answer it hours later:

```python
slot = await client.get_run_slot(receipt.run_ref)
print(slot.question["prompt"])  # Publish this draft?

await client.answer(receipt.run_ref, pause_id=slot.pause_id, value=True)

await client.follow(receipt.run_ref, deadline=30)
outcome = await client.result(receipt.run_ref)
print(outcome.outputs["published"])  # A post about durable work
```

Pass the `pause_id` you read. If someone else answered first, your call raises `PauseAlreadySettledError` and their answer stands.

## Rerun

```python
again = await client.rerun(receipt.run_ref)
print(again.workflow_id)  # post-42-retry-1
```

A rerun repeats a finished run with the same inputs under a new id. It reuses the steps that already completed, which is what you want after a failure. Pass `fresh=True` to execute every step again. For different inputs, submit new work.

## See what the work cost

```python
from hypergraph import RunHomeReadModel

read = RunHomeReadModel(client)
timings = await read.node_timings(run_ids=[receipt.workflow_id, again.workflow_id])
for step in timings.nodes:
    print(step.node_name, step.executions, step.total_seconds)
```

`run_ids` names the runs to add up; the default `limit` of 200 still applies, so raise it if you pass more ids. Leave it out for the newest 200 runs, or narrow with `definition=` or `batch=`. See [What did the work cost?](../06-api-reference/host.md#what-did-the-work-cost).

## Limit how much runs at once

```python
runtime = HostRuntime(
    "./data/runs.db",
    deployment_version="2026.12.1",
    worker_id="web-1",
    max_active_runs=8,
    max_admission_units=64,
)
```

`max_active_runs` caps how many runs execute at once. `max_admission_units` caps their total cost, for work of uneven size: `submit_batch(..., admission_cost="page_count")` takes each item's cost from one of its fields, and any other run costs 1. Work over a limit waits its turn. Both limits are stored in the file: leaving one out keeps the stored value, and `None` removes it. See [Host Work Admission](../06-api-reference/host.md#host-work-admission).

## Shut down

```python
await runtime.close()
```

`close()` stops taking new work, gives running work time to finish and closes the file. Anything still queued waits for the next start.

## Give every live worker its own name

`worker_id` tells the Run Home whose work is whose. A worker holds its name for as long as it lives:

- **A restarted worker keeps its name.** The name is free as soon as the old process is gone, even after a crash, so the new one takes it back and resumes its unfinished work at once. Under a new name it waits for the old claim to expire (90 seconds by default).
- **A second live worker does not get the name.** It runs as `<worker_id>@<random>` and logs a warning. It leaves the first worker's runs alone and takes other work.

So a rolling deploy, where the old and new processes overlap, does not run a step twice. The new process keeps its `web-1@…` name until it restarts. Give each live worker its own `worker_id` to avoid the warning and to let every one of them resume at once after a crash.

## Deploy a changed retry policy

A run remembers the `retry` and `timeout` settings of its nodes. If a deploy changes them, a run that already started cannot continue under the new settings. The worker refuses to resume it ([`RetryPolicyChangedError`](../06-api-reference/errors.md#retrypolicychangederror-hg_retry_policy_changed)) before any of its steps run, and settles it as failed. Work that has not started yet is not affected, and neither is a run that already finished.

Before you deploy such a change:

1. Let started runs finish, including the ones waiting for an answer.
2. Then deploy.

Keep `deployment_version` the same for such a change. It is part of what a run is matched on: work accepted under one version waits, unclaimed, until a worker serves that version again or [accepts it explicitly](../06-api-reference/host.md#definition-identity-and-accepts).

If a run was already caught by the change, `follow()` returns it as failed, the last entry in its history carries `reason: "resume_refused"` and `error: "RetryPolicyChangedError"`, and the worker logs a warning with the traceback. It no longer holds an admission slot. Rerun it to finish the work under the new settings:

```python
revived = await client.rerun(receipt.run_ref)
```

The rerun reuses the steps that completed. The step that was running when the old process stopped runs again, so check which side effects it already had.

## Related

- [Durable Host reference](../06-api-reference/host.md): batches, admission limits, scheduling, forks and every error
- [Human-in-the-Loop](../03-patterns/07-human-in-the-loop.md): writing the question
- [Retry Transient Failures](retry-transient-failures.md): retry and timeout policies
- [Checkpointers](../06-api-reference/checkpointers.md): saved runs without a host
