"""Load immutable public fixtures and check real upstream repairs."""

import hashlib
import json
from pathlib import Path
import subprocess
import sys
import tempfile

HERE = Path(__file__).resolve().parent
MODULES = {"roman": "roman", "toml": "toml.decoder", "tags": "packaging.tags", "json": "simplejson.decoder"}


def digest(text):
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def load(directory):
    files = {}
    for item in json.loads((HERE / "fixtures.json").read_text(encoding="utf-8")):
        name = item["name"]
        data = (directory / name).read_bytes().decode("utf-8")
        if digest(data) != item["sha256"]:
            raise ValueError(f"Fixture mismatch: {name}")
        files[name] = data
    return files


def run(files, key, source, modules=None, stage=1, value=None):
    with tempfile.TemporaryDirectory(prefix="task-replay-") as folder:
        root = Path(folder)
        module = MODULES[key]
        target = root.joinpath(*module.split(".")).with_suffix(".py")
        if target.parent != root:
            target.parent.mkdir()
            (target.parent / "__init__.py").touch()
            for name, data in files.items():
                if name.startswith(key + "-") and name.count("-") == 1:
                    (target.parent / name.split("-")[1]).write_bytes(data.encode("utf-8"))
        target.write_bytes(source.encode("utf-8"))
        for name, data in (modules or {}).items():
            if name not in ("bridge.py", "service.py"):
                raise ValueError(name)
            (root / name).write_bytes(data.encode("utf-8"))
        cmd = [sys.executable, "-IBS", str(HERE / "worker.py"), key, module, str(stage), json.dumps(value)]
        result = subprocess.check_output(cmd, cwd=root, timeout=10, encoding="utf-8",
                                         env={"HOME": folder, "TMPDIR": folder, "TZ": "UTC"})
        return json.loads(result)


def calibrate(files):
    observed = {}
    for key in MODULES:
        for repair in (1, 2):
            label = f"{key}-{repair}"
            for version in ("base", "fix"):
                name = f"{label}-{version}"
                checks = run(files, key, files[name + ".py"])["upstream"]
                relevant = {k: v for k, v in checks.items() if k.startswith(("keep.", f"fix{repair}."))}
                if (not any(k.startswith("fix") for k in relevant)
                        or not all(v == (k.startswith("keep.") or version == "fix") for k, v in relevant.items())):
                    raise ValueError(f"{name} failed calibration: {relevant}")
                observed[name] = relevant
    return observed
