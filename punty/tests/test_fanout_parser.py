from punty.runtime.fanout import parse_literal_fanout


def test_parse_literal_fanout() -> None:
    assert parse_literal_fanout(
        "fan out 2 agents, the first responds with 'A' the second respondsd with 'B'"
    ) == ["A", "B"]


def test_parse_literal_fanout_rejects_ambiguous_or_unbounded_requests() -> None:
    assert parse_literal_fanout("fan out 2 agents to investigate") is None
    assert parse_literal_fanout("fan out 99 agents, each responds with 'A'") is None
