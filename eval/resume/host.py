"""Replay in one persistent store per trajectory, with a fresh stdio server on every request."""

import json
from pathlib import Path
import subprocess
import sys

from lydite import store
from lydite.folding import estimate_tokens

from .protocol import BUDGET, HERE, ISSUES


def _call(db, name, arguments):
    request = {"jsonrpc": "2.0", "id": 1, "method": "tools/call",
               "params": {"name": name, "arguments": arguments}}
    output = subprocess.check_output(
        [sys.executable, "-BS", "-m", "lydite", "mcp", "--agent", "history-reader", "--root", str(db)],
        input=json.dumps(request) + "\n", encoding="utf-8", cwd=HERE.parents[1], timeout=30,
    )
    result = json.loads(output)["result"]
    if result.get("isError"):
        raise ValueError(result["content"][0]["text"])
    return result


class TaskHost:
    """Record every request and measured outcome. Carry no draft IDs between calls."""

    def __init__(self, folder: Path, case: str):
        self.case = case
        self.db = folder / "memory"
        self.workspace = folder / "work"
        self.workspace.mkdir(parents=True)
        store.init_store(self.db)
        store.register_project(self.db, case, self.workspace)
        self.writes = self.payload_tokens = 0

    def _artifact(self, name, text, code=()):
        (self.workspace / name).write_text(text + "\n", encoding="utf-8")
        return {"kind": "fact", "name": name, "origin": "tool_verified", "text": text,
                "anchors": [{"anchor_kind": "file_blob", "rel_path": p} for p in [name, *code]]}

    def _save(self, key, entries, summary):
        payload = {"project": self.case, "task_id": "maintenance", "session": key, "fold_key": key,
                   "summary": summary, "candidate_entries": entries}
        _call(self.db, "fold_context", payload)
        self.writes += 1
        self.payload_tokens += estimate_tokens(json.dumps(payload, sort_keys=True))

    def checkpoint(self, stage, state):
        for name, source in state["base"].items():
            (self.workspace / name).write_text(source, encoding="utf-8")
        self._save(f"open-{stage}", [
            self._artifact(f"issue-{stage}", ISSUES[self.case][stage - 1]),
            self._artifact(f"before-{stage}", state["before"], state["base"]),
        ], "Opened task.")
        for name, source in state["tree"].items():
            (self.workspace / name).write_text(source, encoding="utf-8")
        self._save(f"done-{stage}", [
            self._artifact(f"after-{stage}", state["after"], state["tree"]),
        ], state["summary"])

    def resume(self):
        result = _call(self.db, "resume_task", {"project": self.case, "capacity": 4, "max_tokens": BUDGET})
        info = result["structuredContent"]
        text = result["content"][0]["text"]
        if info["text"] != text or info["status"] != "ready":
            raise ValueError("Failed to recover reviewed trajectory")
        return text, {"writes": self.writes, "writer_payload_tokens": self.payload_tokens,
                      "retained": len(info["retained_ids"]), "withheld": info["withheld"]}


def handoff(case, history, mode, host):
    if not history or mode == "cold":
        return "", {}
    if mode == "summary":
        return history[-1]["summary"], {}
    if mode == "requirement":
        return ISSUES[case][0], {}
    if mode == "saved":
        return "\n".join((ISSUES[case][0], history[0]["before"], history[0]["after"])), {}
    if mode == "auto":
        return host.resume()
    raise ValueError(mode)
