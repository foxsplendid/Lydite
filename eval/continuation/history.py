"""Construct a disposable task. The current desk is built independently of the reader."""

from collections import Counter
from pathlib import Path
from unittest.mock import patch

from eval.history_transfer import call
from lydite import folding, invalidation, review, store

from .protocol import OPTIONS, packed

AUX = (
    ("release", "Preview builds use train r{}."),
    ("docs", "The documentation bundle is revision {}."),
    ("support", "The help index is snapshot {}."),
    ("assets", "The illustration set is edition {}."),
)
BLOCK = {"parser": "Pending approval.", "markup": "Evidence has changed.", "style": "Withdrawn."}
# Position among the last few observations, independent of which option the author chose.
TAIL = {"parser": 0, "markup": 2, "style": 4, "groups": 5}
TASK = "maintenance"


def authority(key, stage, initial):
    if stage == 4 and key in BLOCK:
        return None
    if stage <= 2:
        return initial
    if stage == 5:
        return 1 - initial if key == "groups" else initial
    return initial if key == "groups" else 1 - initial


def slot(key, stage):
    return "renewal" if key == "style" and stage == 5 else "contract"


def recover(home, key, topic=None, *, compact=True):
    request = {"project": key, "view": "approved", "capacity": 4, "max_tokens": 600, "compact": compact}
    if topic:
        request["topic"] = "fact:" + topic
    with patch.object(invalidation, "verify_anchor_detailed", wraps=invalidation.verify_anchor_detailed) as check:
        reply = call(Path(home), "resume_task", request)
    data = reply["structuredContent"]
    if (data["text"] != reply["content"][0]["text"] or data["token_estimate"] > 600
            or len(data["retained_ids"]) > 4):
        raise ValueError("Inconsistent recovery budget")
    return {"status": data["status"], "withheld": data["withheld"], "text": data["text"],
            "ids": data["retained_ids"], "anchor_checks": check.call_count,
            "compacted": data.get("compacted_versions", 0), "remaining": data.get("remaining_references")}


def display(data):
    return data["status"] + "\n" + data["text"]


class History:
    def __init__(self, folder, key, initial, test):
        self.home = folder / "store"
        self.work = folder / "public"
        self.work.mkdir(parents=True)
        store.init_store(self.home)
        store.register_project(self.home, key, self.work)
        self.key, self.initial, self.test = key, initial, test
        self.steps = self.aux = 0
        self.cost = Counter()
        self.heads = {}
        self.original = None

    def approve(self, name):
        eid = self.heads[name]
        result = review.apply_review_actions(self.home, project=self.key, confirm=[eid],
                                             reviewer="simulation", for_task=TASK, compact=True)
        if result["approved"] != [eid]:
            raise ValueError("Review was not bound to the intended observation")
        self.cost["approvals"] += 1

    def save(self, name, text, *, event="replace", approve=True):
        self.steps += 1
        ref = f"cp-{self.steps:03}"
        prior = self.heads.get(name)
        if prior:
            header = f"lydite-requirement/1 {event} {prior}"
            text = header + ("\n" + text if text else "")
        file = self.work / (ref + ".txt")
        file.write_bytes((text + "\n").encode())
        if name == "contract" and not prior:
            self.original = (file, file.read_bytes())
        entry = {"kind": "fact", "name": name, "text": text, "origin": "tool_verified",
                 "anchors": [{"anchor_kind": "file_blob", "rel_path": file.name}],
                 **({"supersedes": prior} if prior else {})}
        payload = {"project": self.key, "task_id": TASK, "fold_key": ref, "session": ref,
                   "summary": "Maintenance checkpoint.", "candidate_entries": [entry]}
        result = call(self.home, "fold_context", payload)["structuredContent"]
        eid = self.heads[name] = result["proposed_entries"][0]["id"]
        if store.get_entry(self.home, eid)["text"] != text:
            raise ValueError("The stored evidence was transformed")
        self.cost["checkpoint_tokens"] += folding.estimate_tokens(packed(payload))
        self.cost["writes"] += 1
        if approve:
            self.approve(name)

    def fill(self, total):
        while self.steps < total:
            name, fmt = AUX[self.aux % len(AUX)]
            self.aux += 1
            self.save(name, fmt.format(self.aux))

    def advance(self, stage):
        key = self.key
        if self.steps != (0 if stage == 1 else 24 + 12 * stage):
            raise ValueError("Visits must be consecutive")
        target = 36 + 12 * stage
        choice = authority(key, stage, self.initial)
        self.fill(target - 1 - TAIL[key])
        if stage == 1 or (stage == 3 and key != "groups"):
            self.save("contract", OPTIONS[key][choice])
        elif stage == 2 and self.test:
            self.save("repro", self.test)
        elif stage == 4:
            if key == "parser":
                self.save("contract", OPTIONS[key][self.initial], approve=False)
            elif key == "markup":
                self.original[0].write_bytes(b"Evidence under reconciliation.\n")
            elif key == "style":
                self.save("contract", "", event="withdrawn", approve=False)
        elif stage == 5:
            if key == "parser":
                self.approve("contract")
            else:
                if key == "markup":
                    self.original[0].write_bytes(self.original[1])
                self.save(slot(key, stage), OPTIONS[key][choice])
        self.fill(target)
        if self.steps != target:
            raise ValueError("Unexpected checkpoint count")
        current = ("No authorization. " + BLOCK[key] if choice is None
                   else "Currently approved. " + OPTIONS[key][choice])
        return {"desk": current, "file": self.test or "No validated reproduction."}

    def snapshot(self, stage):
        """Run separate probes for diagnostics. Never supply these offline choices to a reader."""
        key = self.key
        names = {"contract": slot(key, stage), "repro": "repro"}
        views = {name: recover(self.home, key, topic) for name, topic in names.items()}
        views["push"] = recover(self.home, key)
        legacy = recover(self.home, key, compact=False)
        if legacy["status"] != "needs_review" or legacy["withheld"] != {"history_limit": 1}:
            raise ValueError("Legacy history was unexpectedly readable")
        choice = authority(key, stage, self.initial)
        expected = [] if choice is None else [self.heads[names["contract"]]]
        current = views["contract"]
        if (current["ids"] != expected or
                (choice is not None and OPTIONS[key][choice] not in current["text"])):
            raise ValueError("Wrong topic or withheld a valid decision")
        if views["repro"]["ids"] != ([self.heads["repro"]] if "repro" in self.heads else []):
            raise ValueError("Mismatched regression evidence")
        for data in views.values():
            if any(text in data["text"] for i, text in enumerate(OPTIONS[key]) if i != choice):
                raise ValueError("Obsolete agreement leaked")
        return {"views": views, "steps": self.steps, "legacy_blocked": True,
                "cost": dict(self.cost), "choice": choice}
