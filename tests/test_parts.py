import pytest

from mcp_keylocker.keychain import KeychainError, PartedKeychain, in_time


class Small(PartedKeychain):
    label, MAX_BYTES = "small store", 7

    def __init__(self):
        self.d = {}

    def _read(self, entry):
        return self.d.get(entry)

    def _write(self, entry, name, data):
        assert len(data) <= 7 or data.startswith(b"mcp-keylocker-parts:")
        data.decode("utf-8")  # never cut inside a character
        self.d[entry] = data

    def _remove(self, entry):
        self.d.pop(entry, None)


def test_long_keys_are_split_and_leave_nothing_behind():
    s = Small()
    for value in ("\u2614" * 20, "abcdefgh", "abcdefg", "a\u00e9" * 9, ""):
        s.set("n", value)
        assert s.get("n") == value
    assert list(s.d) == ["n"]
    s.set("n", "x" * 30)
    del s.d["n#part2"]
    with pytest.raises(KeychainError, match="Part of"):
        s.get("n")
    assert s.delete("n") and not s.d and not s.delete("n")


def test_a_store_that_never_answers_doesnt_hang_the_server():
    import threading

    assert in_time(lambda: 5, 5, "late") == 5
    with pytest.raises(KeychainError, match="late"):
        in_time(lambda: threading.Event().wait(3), 0.05, "late")
