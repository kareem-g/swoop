"""Six clocks: every action logs where its time went, as local JSONL.

observation  - capturing + preparing the frame
transport    - sending the request to the provider
inference    - waiting for the model to produce this command line
dispatch     - safety gate + handing the command to the executor
app_response - executor running it / the app reacting (settle wait)
feedback     - capturing the result frame for the next turn
"""
from __future__ import annotations

import json
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path

CLOCKS = ("observation", "transport", "inference", "dispatch",
          "app_response", "feedback")


@dataclass
class ActionTiming:
    command: str
    turn: int = 0
    observation_ms: float = 0.0
    transport_ms: float = 0.0
    inference_ms: float = 0.0
    dispatch_ms: float = 0.0
    app_response_ms: float = 0.0
    feedback_ms: float = 0.0
    outcome: str = "ok"          # ok | blocked | declined | error | dry-run
    note: str = ""

    @property
    def total_ms(self) -> float:
        return sum(getattr(self, f"{c}_ms") for c in CLOCKS)

    def to_dict(self) -> dict:
        d = {"command": self.command, "turn": self.turn,
             "outcome": self.outcome, "note": self.note,
             "total_ms": round(self.total_ms, 1)}
        for c in CLOCKS:
            d[f"{c}_ms"] = round(getattr(self, f"{c}_ms"), 1)
        return d


class RunLog:
    """Append-only JSONL under runs/<run-id>.jsonl (local only)."""

    def __init__(self, runs_dir: Path, request: str = "",
                 provider: str = "", mode: str = "dry-run") -> None:
        runs_dir.mkdir(parents=True, exist_ok=True)
        self.run_id = time.strftime("%Y%m%d-%H%M%S") + "-" + uuid.uuid4().hex[:6]
        self.path = runs_dir / f"{self.run_id}.jsonl"
        self._fh = open(self.path, "a", encoding="utf-8")
        self.write({"type": "run_start", "run_id": self.run_id,
                    "ts": time.time(), "request": request,
                    "provider": provider, "mode": mode})

    def write(self, record: dict) -> None:
        self._fh.write(json.dumps(record) + "\n")
        self._fh.flush()

    def action(self, timing: ActionTiming) -> None:
        self.write({"type": "action", "ts": time.time(), **timing.to_dict()})

    def finish(self, summary: str) -> None:
        self.write({"type": "run_end", "ts": time.time(), "summary": summary})
        self._fh.close()


def load_run(path: Path) -> list[dict]:
    records = []
    for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
        line = line.strip()
        if line:
            try:
                records.append(json.loads(line))
            except json.JSONDecodeError:
                continue
    return records


def replay_table(records: list[dict]) -> str:
    actions = [r for r in records if r.get("type") == "action"]
    start = next((r for r in records if r.get("type") == "run_start"), {})
    end = next((r for r in records if r.get("type") == "run_end"), {})
    lines = []
    if start:
        lines.append(f"run {start.get('run_id', '?')}  "
                     f"provider={start.get('provider', '?')}  "
                     f"mode={start.get('mode', '?')}")
        lines.append(f"request: {start.get('request', '')}")
    header = (f"{'#':>3} {'turn':>4} {'observ':>7} {'transp':>7} "
              f"{'infer':>7} {'dispat':>7} {'app':>7} {'feedbk':>7} "
              f"{'total':>8}  outcome  command")
    lines.append(header)
    lines.append("-" * len(header))
    totals = {c: 0.0 for c in CLOCKS}
    for i, a in enumerate(actions, 1):
        cells = []
        for c in CLOCKS:
            v = float(a.get(f"{c}_ms", 0.0))
            totals[c] += v
            cells.append(f"{v:7.0f}")
        lines.append(f"{i:>3} {a.get('turn', 0):>4} " + " ".join(cells) +
                     f" {float(a.get('total_ms', 0)):8.0f}  "
                     f"{a.get('outcome', ''):<8} {a.get('command', '')}")
    if actions:
        cells = " ".join(f"{totals[c]:7.0f}" for c in CLOCKS)
        lines.append(f"{'sum':>3} {'':>4} {cells} "
                     f"{sum(totals.values()):8.0f}")
        n = len(actions)
        cells = " ".join(f"{totals[c] / n:7.0f}" for c in CLOCKS)
        lines.append(f"{'avg':>3} {'':>4} {cells} "
                     f"{sum(totals.values()) / n:8.0f}")
    for t in records:
        if t.get("type") == "turn":
            lines.append(
                f"turn {t.get('turn')}: total {t.get('turn_total_ms', 0):.0f} "
                f"observ {t.get('observation_ms', 0):.0f} "
                f"elements {t.get('elements_ms', 0):.0f} "
                f"startup {t.get('startup_ms', 0):.0f} "
                f"first_chunk {t.get('first_chunk_ms', 0):.0f} "
                f"stream {t.get('stream_ms', 0):.0f} "
                f"image {t.get('image_kb', 0)}KB"
                + (" warm" if t.get("warm") else ""))
    lines.append("(all times in ms)")
    if end:
        lines.append(f"summary: {end.get('summary', '')}")
    return "\n".join(lines)
