"""Fixed, data-only welcome feature in a disposable local workspace."""
from __future__ import annotations

import json
from pathlib import Path
from tempfile import TemporaryDirectory


def welcome_reply(root: Path, *, member_joined: bool) -> str | None:
    if not member_joined:
        return None
    config = json.loads((root / "welcome.json").read_text(encoding="utf8"))
    if type(config) is not dict or set(config) != {"welcome_text"} or type(config["welcome_text"]) is not str:
        raise ValueError("invalid welcome configuration")
    return config["welcome_text"]


def _write(root, text):
    data = json.dumps({"welcome_text": text}, ensure_ascii=False, indent=2) + "\n"
    with (root / "welcome.json").open("x", encoding="utf8") as f:
        f.write(data)


def _files(root):
    result = {}
    for file in root.iterdir():
        if file.is_symlink() or not file.is_file():
            raise ValueError("unexpected entry")
        result[file.name] = file.read_bytes()
    return result


def verify(root, baseline, expected):
    current = _files(root)
    changed = {name for name in current.keys() | baseline.keys() if current.get(name) != baseline.get(name)}
    if changed != {"welcome.json"}:
        raise ValueError("change outside approved scope")
    if (welcome_reply(root, member_joined=True) != expected
            or welcome_reply(root, member_joined=False) is not None):
        raise ValueError("welcome behavior mismatch")
    return current["welcome.json"]


def implement(before, after):
    """No input path or executable content. Return only the verified artifact."""
    with TemporaryDirectory(prefix="rsi-trial-") as directory:
        root = Path(directory)
        _write(root, before)
        (root / "ordinary.json").write_text("{}", encoding="utf8")
        baseline = _files(root)
        (root / "welcome.json").unlink()
        _write(root, after)
        return verify(root, baseline, after)
