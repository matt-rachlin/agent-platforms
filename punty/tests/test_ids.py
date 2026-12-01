from punty.ids import new_id


def test_ids_are_prefixed_unique_and_sortable() -> None:
    values = [new_id("run") for _ in range(100)]
    assert len(values) == len(set(values))
    assert all(value.startswith("run_") for value in values)
    assert values == sorted(values)
