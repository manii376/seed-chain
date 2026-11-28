"""Durable per-attempt ledger for evaluation runs (MP16 H-1).

Every outbound model HTTP attempt gets a unique attempt id and is written to an append-only
JSON Lines file *before* it is dispatched, so an interruption while a request is in flight
leaves a record. One file per run (next to the checkpoint); one writer (the harness process,
single-threaded asyncio, synchronous writes), each event flushed and fsynced.

Lifecycle of one attempt (events; the latest by precedence wins, a terminal state is never
replaced by an uncertain one):

  reserved          the request-attempt cap slot is taken; nothing sent yet
  dispatch_started  the request is about to be handed to the transport (it may have left)
  response_received an HTTP response arrived (any status: the provider received it)
  transport_failed  the transport raised without a response (delivery unknown, never assumed
                    free; billing of such requests is not established)

Derived states when a ledger is read back after the run stopped:
  interrupted_unknown      dispatch_started with no outcome: possibly sent, receipt unknown
  reserved_not_dispatched  reserved only: the transport was never called

`settled` events link attempts to the call record that reports their usage. An attempt whose
call never settled has unknown usage. Whether the provider received an uncertain attempt
cannot be known locally: it is counted as possibly sent, never as a confirmed receipt. No
idempotency key is sent: OpenRouter documents none for chat completions.
"""

from __future__ import annotations

import json
import os
import uuid
from collections import Counter
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

VERSION = "attempt-ledger-v2"  # header line, exclusive creation, response metadata
RESERVED, DISPATCHED = "reserved", "dispatch_started"
RECEIVED, TRANSPORT_FAILED = "response_received", "transport_failed"
INTERRUPTED, NOT_DISPATCHED, IN_FLIGHT = (
    "interrupted_unknown",
    "reserved_not_dispatched",
    "in_flight",
)
_RANK = {
    RESERVED: 0,
    NOT_DISPATCHED: 0,
    DISPATCHED: 1,
    IN_FLIGHT: 1,
    INTERRUPTED: 1,
    RECEIVED: 2,
    TRANSPORT_FAILED: 2,
}  # higher wins; terminal states are final
JUDGE_AGENTS = {"unsupported_claim_judge", "pairwise_judge"}
HEADER = "ledger_header"


class LedgerWriteError(BaseException):
    """The durable attempt ledger could not be written: accounting can no longer be guaranteed.

    A BaseException on purpose, like KeyboardInterrupt: no per-step `except Exception` (an arm,
    a pipeline stage, a judge) may turn it into an ordinary model failure. The ledger latches:
    after the first failure every further reservation raises too, so no request is sent."""


def _now() -> str:
    return datetime.now(UTC).isoformat(timespec="milliseconds")


def kind_of(agent: str | None) -> str:
    return "judge" if agent in JUDGE_AGENTS else "generation"


class AttemptLedger:
    def __init__(self, path: Path, run_uid: str) -> None:
        """Create a new ledger. The file must not exist (exclusive creation): a run never
        appends to, or adopts, a ledger it did not create. Its first line is a header naming the
        run, written durably."""
        self.path, self.run_uid = Path(path), run_uid
        self.records: dict[str, dict[str, Any]] = {}
        self.problems: list[str] = []
        self.failed: str | None = None  # set once a write failed: the ledger refuses all writes
        try:
            self._f = open(self.path, "x", encoding="utf-8")  # noqa: SIM115 - kept open for the run
        except FileExistsError as e:
            raise LedgerWriteError(
                f"ledger {self.path.name} already exists; refusing to append"
            ) from e
        except OSError as e:
            raise LedgerWriteError(f"cannot create ledger {self.path.name}: {e}") from e
        self._write({"event": HEADER, "run_uid": run_uid, "version": VERSION, "ts": _now()}, True)

    # ------------------------------------------------------------ writing
    def _write(self, event: dict[str, Any], durable: bool) -> None:
        if self.failed:
            raise LedgerWriteError(f"ledger unusable after an earlier write failure: {self.failed}")
        try:
            self._f.write(json.dumps(event, ensure_ascii=False) + "\n")
            self._f.flush()
            if durable:  # fsync: this and every earlier line survive a crash from here on
                os.fsync(self._f.fileno())
        except (OSError, ValueError) as e:  # disk full, permission, closed file, fsync failure
            self.failed = f"{type(e).__name__}: {e}"
            self.problems.append(f"write failed ({event.get('event')}): {self.failed}")
            raise LedgerWriteError(f"attempt ledger write failed: {self.failed}") from e

    def _apply(self, ev: dict[str, Any]) -> None:
        if ev.get("event") == HEADER:
            return
        aid = ev["attempt_id"]
        r = self.records.setdefault(aid, {"attempt_id": aid})
        e = ev["event"]
        if e == "settled":
            r["settled"], r["logical_call_outcome"] = True, ev.get("outcome")
            return
        if e == "imported":  # a record carried from an earlier run's ledger
            rec = ev["record"]
            if _RANK.get(rec.get("state"), -1) >= _RANK.get(r.get("state"), -1):
                r.update({k: v for k, v in rec.items() if k != "settled"})
            r["settled"] = bool(r.get("settled") or rec.get("settled"))
            r.setdefault("imported_from", ev.get("source"))
            return
        if _RANK[e] >= _RANK.get(r.get("state"), -1):  # never downgrade a terminal state
            r["state"] = e
        for k, v in ev.items():
            if k not in ("event", "ts", "attempt_id") and v is not None:
                r[k] = v
        r[f"{e}_at"] = ev["ts"]

    def emit(self, event: str, attempt_id: str, durable: bool | None = None, **data: Any) -> None:
        """Only `dispatch_started` must be durable before the request leaves (it also makes the
        `reserved` line before it durable). A lost outcome or settle line after a crash leaves
        the attempt uncertain, never missing."""
        ev = {"event": event, "attempt_id": attempt_id, "ts": _now(), **data}
        self._write(ev, durable=event == DISPATCHED if durable is None else durable)
        self._apply(ev)

    def reserve(self, *, item: Any, arm: Any, agent: str, logical_call_id: str, retry_index: int,
                model: str) -> str:  # fmt: skip
        aid = uuid.uuid4().hex
        self.emit(RESERVED, aid, run_uid=self.run_uid, item=item, arm=arm, agent=agent,
                  kind=kind_of(agent), logical_call_id=logical_call_id, retry_index=retry_index,
                  model=model)  # fmt: skip
        return aid

    def import_records(self, records: dict[str, dict[str, Any]], source: str) -> int:
        """Carry an earlier run's attempts forward (resume). Keyed by attempt id: importing the
        same attempt again never duplicates it."""
        n = 0
        for aid, rec in records.items():
            self.emit("imported", aid, durable=False, source=source, record=rec)
            n += 1
        if n:  # the whole import is durable before the run starts
            self._write({"event": "import_done", "attempt_id": "-", "source": source,
                         "count": n, "ts": _now()}, True)  # fmt: skip
        return n

    def close(self) -> None:
        if not self._f.closed:
            self._f.close()

    # ------------------------------------------------------------ reading
    @staticmethod
    def load(path: Path) -> tuple[dict[str, dict[str, Any]], list[str]]:
        records, problems, _ = AttemptLedger.read(path)
        return records, problems

    @staticmethod
    def read(path: Path) -> tuple[dict[str, dict[str, Any]], list[str], dict[str, Any] | None]:
        """Fold a ledger file into one record per attempt id, plus its header. A truncated or
        unreadable line (a crash mid-write) is skipped and reported; unresolved attempts become
        uncertain. Nothing is invented: a record keeps only what its events reported."""
        tmp = AttemptLedger.__new__(AttemptLedger)
        tmp.records, tmp.problems = {}, []
        header = None
        try:
            lines = Path(path).read_text(encoding="utf-8").splitlines()
        except OSError as e:
            return {}, [f"ledger unreadable: {type(e).__name__}"], None
        for n, line in enumerate(lines, 1):
            if not line.strip():
                continue
            try:
                ev = json.loads(line)
                if ev.get("event") == HEADER:
                    header = header or ev
                elif ev.get("event") != "import_done":
                    tmp._apply(ev)
            except (ValueError, KeyError, TypeError, AttributeError):
                tmp.problems.append(f"line {n} unreadable (truncated write?)")
        for r in tmp.records.values():
            r["state"] = resolve(r.get("state"), live=False)
        return tmp.records, tmp.problems, header

    def own_records_run_uids(self) -> set[str]:
        return {
            r["run_uid"]
            for r in self.records.values()
            if r.get("run_uid") and not r.get("imported_from")
        }

    def summary(self, *, live: bool = True) -> dict[str, Any]:
        return summarise(self.records, live=live, problems=self.problems)


def resolve(state: str | None, *, live: bool) -> str:
    """A stored state as reported: unresolved dispatches are in flight while the run is live,
    and uncertain once it has stopped."""
    if state == DISPATCHED:
        return IN_FLIGHT if live else INTERRUPTED
    if state == RESERVED:
        return RESERVED if live else NOT_DISPATCHED
    return state or NOT_DISPATCHED


def summarise(records: dict[str, dict[str, Any]], *, live: bool, problems: list[str] | None = None,
              ) -> dict[str, Any]:  # fmt: skip
    out: dict[str, Any] = {"version": VERSION}
    for kind in ("generation", "judge"):
        rs = [r for r in records.values() if r.get("kind", kind_of(r.get("agent"))) == kind]
        states = Counter(resolve(r.get("state"), live=live) for r in rs)
        dispatched = [r for r in rs if resolve(r.get("state"), live=live) != NOT_DISPATCHED
                      and resolve(r.get("state"), live=live) != RESERVED]  # fmt: skip
        unsettled = [r for r in dispatched if not r.get("settled")]
        out[kind] = {
            "attempts_recorded": len(rs),
            "attempts_possibly_sent": len(
                dispatched
            ),  # every dispatched attempt, uncertain ones too
            "confirmed_response_received": states[RECEIVED],
            "confirmed_transport_failed": states[TRANSPORT_FAILED],
            "uncertain_in_flight": states[INTERRUPTED] + states[IN_FLIGHT],
            "reserved_not_dispatched": states[NOT_DISPATCHED] + states[RESERVED],
            "unsettled_attempts": len(unsettled),  # usage unknown: never counted as free
            "usage_complete": not unsettled,
            "by_state": dict(states),
        }
    out["problems"] = list(problems or [])
    out["note"] = (
        "attempts_possibly_sent counts every dispatched attempt exactly once by attempt "
        "id, including uncertain ones; an uncertain attempt is not a confirmed provider "
        "receipt and its usage and cost are unknown"
    )
    return out


class LedgerScope:
    """What a Runner sees: the ledger bound to one item and one arm (or judgment)."""

    def __init__(self, ledger: AttemptLedger, item: Any, arm: Any) -> None:
        self.ledger, self.item, self.arm = ledger, item, arm

    def reserve(self, *, agent: str, logical_call_id: str, retry_index: int, model: str) -> str:
        return self.ledger.reserve(item=self.item, arm=self.arm, agent=agent,
                                   logical_call_id=logical_call_id, retry_index=retry_index,
                                   model=model)  # fmt: skip

    def dispatch(self, aid: str) -> None:
        self.ledger.emit(DISPATCHED, aid)

    def finish(self, aid: str, outcome: str, **info: Any) -> None:
        self.ledger.emit(outcome, aid, **info)

    def settle(self, aid: str, outcome: str) -> None:
        self.ledger.emit("settled", aid, outcome=outcome)
