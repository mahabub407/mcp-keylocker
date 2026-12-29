"""mcp-keylocker with its keychain swapped for a JSON file, for tests only."""

import json
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))

from mcp_keylocker import cli, keychain  # noqa: E402


class FileKeychain(keychain.Keychain):
    label = "test keychain"

    def __init__(self, path):
        self.path = Path(path)

    def _all(self):
        return json.loads(self.path.read_text("utf-8")) if self.path.exists() else {}

    def get(self, name):
        return self._all().get(name)

    def set(self, name, value):
        self.path.write_text(json.dumps({**self._all(), name: value}), "utf-8")

    def delete(self, name):
        d = self._all()
        gone = d.pop(name, None) is not None
        self.path.write_text(json.dumps(d), "utf-8")
        return gone


if __name__ == "__main__":
    keychain.use(FileKeychain(os.environ["FAKE_KEYCHAIN"]))
    raise SystemExit(cli.main())
