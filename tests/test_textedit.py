import json
import sys

import pytest

from mcp_keylocker import textedit as t


def test_jsonc_edit_keeps_everything_else():
    text = '// top\n{\n\t"a": {"x": "1" /* one */, "y": [1, 2,],},\n\t"b": "k\\u00e9y", // tail\n}\n'
    root = t.parse_json(text)
    assert root.value == {"a": {"x": "1", "y": [1, 2]}, "b": "k\u00e9y"}
    new = t.apply(text, t.json_edits(text, root, {"a": {"x": "2", "y": [1, 2]}, "b": "z"}))
    assert new == text.replace('"1"', '"2"').replace('"k\\u00e9y"', '"z"')


def test_json_agrees_with_the_standard_parser():
    for v in ({}, [], {"a": [True, False, None, -1.5e3, "\n\"\\/\u2603"]}, {"": {"deep": [{}, [[]]]}}):
        for indent in (None, 4):
            assert t.parse_json(json.dumps(v, indent=indent)).value == v


@pytest.mark.parametrize("bad", ['{"a" 1}', '{"a": 1', '[1 2]', '{"a": 1} x', '{"a": 1, "a": 2}', "{'a': 1}", '{"a": "x\ny"}', "/* x"])
def test_bad_json_is_refused(bad):
    with pytest.raises(ValueError):
        t.parse_json(bad)


def test_new_object_uses_the_files_indentation():
    text = '{\r\n    "s": {\r\n        "one": {"url": "u"}\r\n    }\r\n}\r\n'
    root = t.parse_json(text)
    new = t.apply(text, t.json_edits(text, root, {"s": {"one": {"command": "c", "args": ["a"]}}}))
    assert new == '{\r\n    "s": {\r\n        "one": {\r\n            "command": "c",\r\n            "args": [\r\n                "a"\r\n            ]\r\n        }\r\n    }\r\n}\r\n'


@pytest.mark.skipif(sys.version_info < (3, 11), reason="TOML needs Python 3.11")
class TestToml:
    TEXT = '''# mine
model = "gpt" # keep

[mcp_servers.gh]   # github
command = "npx"
args = [
  "-y", # yes
  'pkg',
]
[mcp_servers.gh.env]
TOKEN = "abc"
"odd key" = """multi
line"""

[mcp_servers."my db"]
command = 'uvx'
env = { DB_PASSWORD = "x#y", N = 1 }
env.more.deep = 2

[mcp_servers.web]
url = "https://w.example/mcp"
http_headers = { Authorization = "Bearer abc", "X-A" = "1" }
startup_timeout_sec = 20
[other]
d = 1979-05-27T07:32:00Z
'''.replace("env.more.deep = 2\n", "")

    def change(self, name, new):
        import tomllib

        data = tomllib.loads(self.TEXT)
        path = ("mcp_servers", name)
        text = t.apply(self.TEXT, t.toml_edits(self.TEXT, path, data["mcp_servers"][name], new))
        data["mcp_servers"][name] = new
        assert tomllib.loads(text) == data
        return text

    def test_env_table(self):
        text = self.change("gh", {"command": "L", "args": ["run", "--", "npx", "-y", "pkg"], "env": {"TOKEN": "{{keychain:a/b}}", "odd key": "multi\nline"}})
        assert "# mine" in text and "# github" in text and '"""multi\nline"""' in text

    def test_inline_env(self):
        self.change("my db", {"command": "L", "args": ["run"], "env": {"DB_PASSWORD": "r", "N": 1}})

    def test_remote_to_bridge(self):
        text = self.change("web", {"command": "L", "args": ["bridge", "u"], "startup_timeout_sec": 20})
        assert "Bearer" not in text

    def test_header_table_is_removed(self):
        import tomllib

        text = '[mcp_servers.w]\nurl = "u"\n[mcp_servers.w.http_headers]\nA = "k"\n[x]\ny = 1'
        old = tomllib.loads(text)["mcp_servers"]["w"]
        new = t.apply(text, t.toml_edits(text, ("mcp_servers", "w"), old, {"command": "L"}))
        assert tomllib.loads(new) == {"mcp_servers": {"w": {"command": "L"}}, "x": {"y": 1}}
