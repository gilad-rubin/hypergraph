# Runners Shared — Agent Guide

The scheduling and state engine. Read this before modifying the focused
`scheduling.py`, `readiness.py`, `value_resolution.py`, `state_restore.py`,
`outputs.py`, `map_inputs.py`, `results.py`, `state.py`, or `template_*.py`
modules. Treat `types.py` as a compatibility re-export surface only.

## `template_sync.py` Is Generated

Never hand-edit `template_sync.py`. Change `template_async.py`, run
`uv run python scripts/gen_sync.py`, and commit both; a pre-commit hook and CI
both run `--check`.
A difference the transform cannot express needs a `# sync:skip` /
`# sync:only` marker WITH a reason — and a marker is a claim that the two
halves genuinely differ, so prefer deleting the difference over adding one.
The constraint behind every existing marker: a sync run must never require
an event loop (`docs/adr/0009-a-sync-run-must-never-require-an-event-loop.md`;
workflow in `dev/CONTRIBUTING.md`).

## Template Exit Ladder (`run_teardown.py`)

Both templates leave through `run_teardown.py`. Never write `reservation.release()`,
`reset_stop_signal(...)`, a dispatcher shutdown, or `inspection_session.finish(...)`
inline in a template: each of the nine exits per file is one `teardown.settle(...)`
or `teardown.settle_completely(...)` call, and a terminal inspection snapshot is one
`InspectionSettlement.publish(...)` or `.abort(...)`.

Pick the exit policy by where you are: an ordinary exit calls `settle(...)`, where
the first failing step stops the rest and the template's `finally` finishes the job;
a setup-failure handler and the template's own `finally` call `settle_completely(...)`,
where every step runs. Both list the same steps in the same order, and
`test_run_teardown.py` pins that order and the resulting effect sequence — a new
teardown step goes into `RunTeardown` AND `AsyncRunTeardown`, into both of their
exit policies, at the same position. Adding it at a call site is how the nine exits
grew three spellings of one guard.

## Node Readiness (`get_ready_nodes`)

A node is ready when ALL of these pass (checked in order):

1. **Gate activation** — `_get_activated_nodes`: node has no controlling gate, OR a gate has routed to it
2. **Startup predecessors** — `_startup_predecessors_satisfied`: all DATA+ORDERING predecessors have executed (CONTROL edges excluded — gate activation is handled separately)
3. **Inputs available** — `has_all_inputs`: all input params exist in state, bound values, or defaults
4. **Wait-for satisfied** — `_wait_for_satisfied`: ordering-only deps exist and are fresh
5. **Needs execution** — `_needs_execution`: never executed, OR inputs changed (stale), OR a routing decision targets this node

After collecting ready nodes, two filters apply:
- **Gate blocking**: if a gate is ready, its targets are blocked this superstep (gate fires first)
- **Wait-for deferral**: on first execution, consumers are deferred if their wait-for producers are also ready

## Gate Activation Rules

`_get_activated_nodes` decides which gated nodes can be scheduled:

| Gate state | Node state | `default_open` | Entrypoints set | Result |
|-----------|-----------|----------------|-----------------|--------|
| Never executed, gate itself activated | Never executed | True | No | **Activated** (first-pass startup) |
| Never executed, gate itself blocked | Never executed | True | No | **Blocked** (transitive chain termination) |
| Never executed | Never executed | True | Yes, node IS entrypoint | **Activated** |
| Never executed | Never executed | True | Yes, node NOT entrypoint | **Blocked** (wait for gate) |
| Never executed | Never executed | False | Any | **Blocked** |
| Executed, live decision=this node | Any | Any | Any | **Activated** |
| Executed, orphaned decision (gate cut off upstream) | Any | Any | Any | **Blocked** (non-END decision dropped) |
| Executed, pending decision but a controller upstream is re-firing | Any | Any | Any | **Blocked** this superstep; if suspension alone empties the frontier, retry unsuspended (decision kept) |
| Executed, decision=other | Any | Any | Any | **Blocked** |
| Executed, decision cleared (stale) | Any | Any | Any | **Blocked** |

**Key insight**: the entrypoint restriction prevents inputless gate targets (like interrupt nodes) from firing before the gate on first pass.

**Transitive chain termination** (issue #220): activation is a shrinking
fixpoint (worklist — linear predicate calls regardless of declaration order).
First-pass `default_open` permission requires the controlling gate itself to
still be activated, so `gate_a -> gate_b -> target` blocks `target` when
`gate_a` decides END or routes elsewhere — data readiness cannot bypass a dead
control path. Explicit entrypoint targets are exempt from the transitive
requirement: the user asked to start there, and the controlling gate may be
outside the active scope.

**Orphaned pending decisions** (issue #220, review finding): a pending
decision is causally live only while its deciding gate is not *cut off* — a
gate is cut off when every controlling gate either currently holds an explicit
decision that excludes it (END or routed elsewhere) or is itself cut off.
Cut-off gates' pending non-END decisions are DELETED before activation
(`_drop_orphaned_decisions`), so a half-consumed multi-target selection cannot
fire targets after the chain was explicitly terminated upstream. The
distinguishing signal that keeps cycles working: a controller whose selection
was merely CONSUMED (decision None) keeps its targets' pending decisions live —
it may re-fire and route to them again. Deletion (not suppression) prevents an
orphaned decision from resurrecting after the upstream exclusion is consumed.
END decisions are never deleted: they activate nothing and stay as terminal
markers.

**Restored decisions**: a step row holds the decision its gate made, before any
target consumed it. A target has acted on it iff it has a `COMPLETED` row after
the gate's latest `COMPLETED` row (`PAUSED` and `FAILED` do not count).
An `@ifelse` decision is read from its saved bool through the current graph's
targets, never from the saved target name, so a fork onto a changed graph
follows the branches that graph has.
`settle_restored_decisions` first drops orphans, because consuming an upstream
exclusion first would revive them, then consumes the acted-on targets through
the same `_consume_decision` as `apply_node_result`. When a resume changes an
input other than a waiting answer, the decision stays and `GraphState.acted_on`
marks those targets instead: they stay activated, so one that reads the changed
input can run, but the decision alone no longer re-triggers them. A gate that
completes again clears its entry.

**Gate-first re-evaluation** (issue #220, review round 2): when a controlling
gate is scheduled to re-execute — the same `_needs_execution` signal that
clears the gate's own stale decision — gates below it in the control chain
are transiently *suspended* (`_compute_suspended_gates`): their pending
decisions do not activate targets this superstep. The re-firing gate delivers
its verdict first; consequences propagate on the next evaluation (a
re-selection re-runs the mid-gate and refreshes its decision; an exclusion
orphans it). Suspension is recomputed from state every evaluation — nothing
is persisted, decisions are kept, and it lifts the moment the controller has
re-fired. It distinguishes "controller decision None because harmlessly
consumed" (downstream decisions stay live) from "controller decision None and
controller is stale" (verdict pending). Independent nodes outside the
re-firing gate's chain — including ungated nodes co-batched in the same
superstep — are unaffected.

## Pending Node Boundaries (`pending_boundaries.py`)

Both runners persist the superstep's runnable node boundaries BEFORE the
first sibling dispatches — never as a side effect of a sibling finishing.
If you move, reorder, or re-batch the ready set (interrupt planning, gate
blocking, new filters), the boundary write must stay after the batch is
final and before `run_superstep_*`, and it must use the same
`superstep_idx + superstep_offset` the StepRecords will carry: a boundary
and its step share one address.

Each node then settles its OWN boundary the moment its result is in hand,
before that result is folded into shared state — `settle_node_boundary_*`
from the superstep functions, not from the runner loop. Do not move it after
the fold: the async fold cannot start until every sibling has returned, so a
mark written there would never survive the kill it exists to describe.

Put boundary logic in `pending_boundaries.py` and call it from both
runners. A boundary is intent, never execution truth — a settlement mark says
the node completed and never what it produced.

## Node-Recorded Facts (`node_context.py`)

`ctx.record` defers a write only to the loop an executor handed over as
`record_loop`, and what a LOST fact costs is decided in
`_resolve_record_failure` alone — both families reach it through
`settle_node_records` / `settle_node_records_sync`, so never re-decide that
policy at an executor. Every executor that injects reaches the context
through `node_context_for`, so a node kind that strips `ctx` at build time
cannot forget to hand it back.

## Staleness (`_is_stale`)

A previously-executed node is stale if any input version changed since last execution.

Two optimization rules skip staleness for non-gated nodes:
1. **Sole Producer Rule** — skip if this node itself produces the param (prevents self-loop re-trigger)
2. **Descendant Producer Rule** (DAGs only) — skip if ALL producers are descendants (prevents downstream writes from triggering upstream re-execution)

Both rules are **disabled for gate-controlled nodes** — gates explicitly drive cycle re-execution.

**Routing as re-trigger**: `_has_pending_activation` checks if a routing decision targets this node. This is essential for inputless gate targets that would otherwise never be stale.

## Interrupt Lifecycle

InterruptNode execution has two paths and one loud error:

1. **Answer-supplied path** (`is_resuming=True` + the answer port in `provided_values`): pass the answer through as the node output and pop the consumed key
2. **Question path**: call the handler, validate its structural question payload, and raise `PauseExecution` with `PauseInfo(value=question, response_key=answer_name)`
3. **Invalid question**: a `None` return or malformed payload raises loudly; handler returns never become dataflow outputs

With a checkpointer, `is_resuming` prevents fresh-run values from masquerading
as a resume payload. Without a checkpointer it is intentionally true so an
answer supplied up front supports headless/CSV/batch execution.

## Durable Pause Slots (`pause_slots.py`)

Both templates commit a pause through `commit_pause_async` /
`commit_pause_sync`: the durable slot, whatever step records are still
buffered, and the `PAUSED` transition go to the backend as ONE call, never as
separate writes. Under `durability="sync"`/`"async"` the paused StepRecord was
already committed by the ordinary per-superstep path, so the atomic unit is
slot + `PAUSED`; the invariant to preserve is that the step record is never
written AFTER the slot, so no reader sees a committed `PAUSED` run without its
question. Keep the two templates identical here even though no shipped sync
runner declares `supports_interrupts` yet.

The slot is addressed by `PauseExecution.superstep`, which the runner sets in
its `except PauseExecution` handler to the same `superstep_idx +
superstep_offset` the paused StepRecord carries — a slot and its step share
one address. A nested pause is re-raised as a FRESH `PauseExecution` by the
GraphNode executor, so the parent addresses it in the parent's own scope and
the slot keeps the parent-facing node name and answer port (see "GraphNode
Boundary Addressing"). Settlement never invents execution truth: a resumed
run still flows through normal `is_resuming` semantics.

## Resume Payload State

`GraphState.values` can contain restored checkpoint state and current-run
inputs. Do not infer "this is an interrupt resume" from the presence of a
GraphNode or InterruptNode output name in `state.values`; normal persisted
outputs can have the same shape. Use explicit runtime resume metadata, and
carry new `GraphState` fields through `copy()` and checkpoint initialization.

An answer is an event: one answer is one new version of its value, equal to the
last or not. `apply_node_result` records it through `record_answer`; every other
output goes through `update_value`, which advances only on a change and is what
lets a cycle settle. Only a question the checkpoint is paused at can take a new
answer: `_waiting_answers` finds the nodes whose latest paused or completed step
is a pause, and the values a resume brings for them wait in `pending_answers`
until the question takes them. An answer sent again after a crash, or a value
given to a run with no checkpoint, is therefore a plain `update_value`.
`take_answers` records what each pass took in `node_answers`, where a GraphNode's
executor first puts the answers its child run reported, so a function branch that
produces the same name stays quiet.

## Saved Executions And Replay

A completed execution is a new `NodeExecution.sequence`, never changed
`input_versions`: a node with no inputs runs again with equal ones. Compare
sequences to tell what a superstep completed.

`initialize_state_with_checkpoint` replays the saved rows through the same
`update_value` and `record_answer` as `apply_node_result`, so a restored version
is the live one. A restored row does not say which outputs were answers, so
every output an interrupt inside the node can answer counts as one: a reader
that runs twice is better than an answer nobody reads. Retention can remove the
row of a write; a consumer row past the replayed version shows it, and the next
write then counts as a change.

An equal value moves no version, so never derive a unique id from versions
alone: `graphnode_child_workflow_id` also passes the child id of the previous
execution.

## Aggregate Status

Shared status helpers in this package define public runner semantics. When
touching `RunStatus`, `MapResult`, or batch summaries, update every consumer
that derives the same status and add tests for mixed outcomes such as
completed+failed, completed+stopped, paused+failed, and empty batches.

## GraphNode Boundary Addressing (`address_for_node_input`)

A `GraphNode`'s inputs are already projected to the parent-facing address:
flat by default, or `"<node.name>.<param>"` when the node was created with
`as_node(namespaced=True)` unless that port was exposed back to a flat name.

State, provided values, and bound values all use this canonical form, so any
code that looks up a node-input value should use that canonical address instead
of guessing a bare or prefixed name:

```python
from hypergraph.runners._shared.value_resolution import address_for_node_input

addr = address_for_node_input(node, param)
if addr in state.values:
    ...
```

The helper is intentionally thin after boundary projection: `node.inputs`
already contains the resolved parent-facing address, so the helper currently
returns `param`. It remains useful as a readable assertion at record/read sites.

**Sites that already use it (canonical examples):**
- `has_input` (readiness check, `value_resolution.py`)
- `get_value_source` (PROVIDED + BOUND + EDGE branches, `value_resolution.py`)
- `_is_stale` (read side, `readiness.py`)
- sync/async `superstep.py` (recording `input_versions` under the same key the
  staleness check reads — record-key MUST equal read-key)
- `runners/daft/operations.py` (DataFrame column naming)

**Trap:** local-name lookups (`state.values[param]`, `param in graph.inputs.bound`,
`param in provided_values`) silently miss namespaced or exposed parent-facing
addresses. Both sides of a record/read pair must agree on the address —
otherwise consumed-version defaults to 0 on read while being recorded as 0,
and "not stale" silently classifies as fresh forever. PR #95 had exactly this
bug at the staleness path (see commit `a3d3277` for the fix).

If you find yourself trying to pass a namespace dict into the helper, the
caller is probably carrying an old pre-projection assumption.

## Common Pitfalls

- **Shared params + cycles**: a node that both consumes and produces `messages` triggers the Sole Producer Rule. Split into separate consume/produce nodes if the node is NOT gate-controlled.
- **Inputless gate targets**: without `_has_pending_activation`, they never re-fire after first execution because `_is_stale` iterates over zero inputs.
- **Control edges vs ordering edges**: control edges are excluded from `startup_predecessors`. If you need ordering, use `wait_for` or data edges. Gates handle control flow separately.
- **Local-name input lookups**: see "GraphNode Boundary Addressing" above. If you're touching `value_resolution.py` / `superstep.py` / an executor and writing `state.values[param]` or `param in node_bound`, route through `address_for_node_input` instead.
