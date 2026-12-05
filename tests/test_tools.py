import pytest

from app.config import Settings
from app.tools import build_registry, safe_eval


def test_safe_eval_arithmetic():
    assert safe_eval("(12*7)+5") == 89
    assert safe_eval("2**10") == 1024


@pytest.mark.parametrize("expr", ["__import__('os').system('ls')", "open('x')", "9**9999"])
def test_safe_eval_rejects_code(expr):
    with pytest.raises((ValueError, OverflowError)):
        safe_eval(expr)


async def test_registry_validates_and_never_raises():
    reg = build_registry(Settings())
    assert (await reg.call("calculator", {"expression": "1+1"})).output == "2"
    bad = await reg.call("calculator", {})
    assert not bad.ok and "Invalid arguments" in bad.output
    unknown = await reg.call("rm_rf", {})
    assert not unknown.ok and "Unknown tool" in unknown.output


async def test_http_get_blocks_non_allowlisted_hosts():
    reg = build_registry(Settings(http_allowlist=["api.github.com"]))
    r = await reg.call("http_get", {"url": "http://169.254.169.254/latest/meta-data"})
    assert not r.ok and "allowlist" in r.output
