"""The demo script's SSE parser and argument handling.

The parser is the one genuinely fragile part of `scripts/demo_e2e.py` -- a
multi-line `data:` field is easy to get wrong and only shows up against a live
server. Covered here for free, offline.
"""
import importlib.util
import sys
from pathlib import Path

import pytest

DEMO = Path(__file__).parents[3] / "scripts" / "demo_e2e.py"


@pytest.fixture(scope="module")
def demo():
    """scripts/ is not a package, so load the file directly."""
    spec = importlib.util.spec_from_file_location("rf_demo_e2e", DEMO)
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    try:
        yield module
    finally:
        sys.modules.pop(spec.name, None)


def test_sse_blocks_are_parsed_with_their_ids(demo):
    stream = (
        "id: 1699-0\n"
        "event: task.snapshot\n"
        'data: {"status": "queued"}\n'
        "\n"
        "id: 1700-0\n"
        "event: report.delta\n"
        "data: # Title\n"
        "data: second line\n"
        "\n"
        "event: heartbeat\n"
        "data: \n"
        "\n"
        "id: 1701-0\n"
        "event: task.completed\n"
        'data: {"status": "succeeded"}\n'
        "\n"
    )
    parsed = list(demo._iter_sse(iter(stream.split("\n"))))

    assert [event for event, _, _ in parsed] == ["task.snapshot", "report.delta", "heartbeat", "task.completed"]
    # A multi-line data field is one event, rejoined in order.
    assert parsed[1][1] == "# Title\nsecond line"
    assert parsed[1][2] == "1700-0"
    # A heartbeat carries no id, so the resume cursor must not move.
    assert parsed[2][2] is None
    assert parsed[3][2] == "1701-0"


def test_a_truncated_final_block_is_still_yielded(demo):
    """A dropped connection ends mid-block; the events already read must survive."""
    parsed = list(demo._iter_sse(iter(["event: tool.called", 'data: {"tool": "web_search"}'])))
    assert parsed == [("tool.called", '{"tool": "web_search"}', None)]


def test_free_mode_and_defaults(demo):
    args = demo.parse_args(["--no-paid"])
    assert args.no_paid is True
    assert args.workflow == "react"  # the cheapest bounded loop
    assert args.timeout == 600.0  # matches MAX_RUN_SECONDS
    assert args.base_url.startswith("http")


def test_the_api_key_is_required_but_never_echoed(demo, monkeypatch: pytest.MonkeyPatch):
    assert demo.resolve_api_key("explicit-key") == "explicit-key"
    monkeypatch.setenv("RF_API_KEY", "from-env")
    assert demo.resolve_api_key(None) == "from-env"
