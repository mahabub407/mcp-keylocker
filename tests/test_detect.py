import pytest
from conftest import GITHUB, OPENAI

from mcp_keylocker import detect


@pytest.mark.parametrize("name,value", [
    ("GITHUB_TOKEN", "abcdef123456"), ("apiKey", "0123456789abcdef"), ("DB_PASSWORD", "hunter22"), ("X-Api-Key", "k-123456"),
    ("ANYTHING", GITHUB), ("whatever", OPENAI), ("AWS_ACCESS_KEY_ID", "AKIAABCDEFGHIJKLMNOP"),
    ("DATABASE_URL", "postgres://me:s3cretpw@db.example.com/app"), ("LINEAR_KEY", "abcdefgh12345678"),
    ("SERVICE_ACCOUNT", "-----BEGIN PRIVATE KEY-----\nabc"), ("OPENAPI_MCP_HEADERS", '{"Authorization": "Bearer ntn_' + "a1" * 15 + '"}'),
])
def test_keys(name, value):
    assert detect.looks_secret(name, value)


@pytest.mark.parametrize("name,value", [
    ("MAX_TOKENS", "4096"), ("TOKEN_FILE", "/run/secrets/x"), ("GITHUB_TOKEN", "${GITHUB_TOKEN}"), ("API_KEY", "${input:key}"),
    ("API_KEY", "YOUR_API_KEY"), ("API_KEY", "<your key>"), ("API_KEY", "op://vault/item/key"), ("AUTH_TYPE", "bearer"),
    ("CLIENT_ID", "0123456789abcdef0123"), ("API_KEY", "{{keychain:a/b}}"), ("KEY_PATH", "C:\\keys\\id"), ("SSH_KEY", "~/.ssh/id_ed25519"),
    ("AUTH_URL", "https://login.example.com/oauth"), ("LOG_LEVEL", "debug"), ("API_KEY", ""), ("AUTH", "none"), ("KEYBOARD", "qwertyuiop12"),
    ("TOKEN_URL", "https://example.com/token"), ("API_TOKEN", "%API_TOKEN%"), ("API_TOKEN", "$API_TOKEN"),
])
def test_not_keys(name, value):
    assert not detect.looks_secret(name, value)


def test_header_scheme_stays_outside():
    h = detect.in_header("Authorization", "Bearer abc123def")
    assert (h.before, h.secret) == ("Bearer ", "abc123def")
    assert detect.in_header("Authorization", "Bearer ${TOKEN}") is None
    assert detect.in_header("X-Workspace", "main") is None


@pytest.mark.parametrize("url,secret", [
    ("https://a.example/mcp?api_key=k123456789&x=1", "k123456789"),
    ("https://me:pw12345@a.example/mcp", "pw12345"),
    ("https://a.example/s/" + "a1b2" * 10 + "/mcp", "a1b2" * 10),
])
def test_urls(url, secret):
    h = detect.in_url(url)
    assert h.secret == secret and h.template(secret) == url


def test_plain_urls():
    for u in ("https://api.githubcopilot.com/mcp/", "https://a.example/mcp?mode=fast", "http://localhost:3000/mcp"):
        assert detect.in_url(u) is None


@pytest.mark.parametrize("args,i,secret", [
    (["--api-key", "abc12345"], 1, "abc12345"), (["--api-key=abc12345"], 0, "abc12345"),
    (["-e", "GITHUB_TOKEN=abc12345"], 1, "abc12345"), (["--env=GITHUB_TOKEN=abc12345"], 0, "abc12345"),
    (["--header", "Authorization: Bearer abc12345"], 1, "abc12345"), (["--header", "Authorization:Bearer abc12345"], 1, "abc12345"),
    (["postgres://u:abc12345@h/db"], 0, "abc12345"), (["--dsn=postgres://u:abc12345@h/db"], 0, "abc12345"),
    (["https://x.example/mcp?token=abc12345"], 0, "abc12345"), ([GITHUB], 0, GITHUB),
])
def test_args(args, i, secret):
    h = detect.in_arg(args, i)
    assert h and h.secret == secret and h.template(secret) == args[i]


def test_ordinary_args():
    args = ["-y", "@modelcontextprotocol/server-filesystem", "/home/me/token", "--port", "8080", "--max-tokens", "100000", "-e", "GITHUB_TOKEN"]
    assert not any(detect.in_arg(args, i) for i in range(len(args)))


@pytest.mark.parametrize("token", [
    "gsk_" + "a1B2" * 6,
    "xai-" + "c3D4" * 6,
    "pplx-" + "e5F6" * 6,
    "SG." + "a1B2c3D4e5F6g7H8" + "." + "i9J0k1L2m3N4o5P6",
    "glsa_" + "q7R8_" * 5,
])
def test_provider_key_shapes_in_args(token):
    h = detect.in_arg([token], 0)
    assert h is not None and h.secret == token


@pytest.mark.parametrize("word", [
    "gsk_test",
    "xai-example",
    "pplx-docs",
    "SG.test",
    "glsa_name",
])
def test_ordinary_words_with_provider_prefixes_ignored(word):
    assert detect.in_arg([word], 0) is None
    assert not detect.looks_secret("VALUE", word)
