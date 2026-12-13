import pytest

from plugins.trade.agents import x_hyperliquid_agent as hl


def parse(statuses):
    return hl._order_response_details(
        {
            "status": "ok",
            "response": {
                "type": "order",
                "data": {"statuses": statuses},
            },
        },
        len(statuses),
    )


@pytest.mark.parametrize("rejected_index", range(5))
def test_partial_batch_counts_all_accepted(rejected_index):
    statuses = [
        {"resting": {"oid": 1000 + i}}
        for i in range(5)
    ]

    statuses[rejected_index] = {
        "error": "Order must have minimum value"
    }

    result = parse(statuses)

    ok, accepted, rejected, oids, records, code, reason, branch = result

    assert not ok
    assert accepted == 4
    assert rejected == 1

    assert oids == [
        1000 + i for i in range(5)
        if i != rejected_index
    ]

    assert len(records) == 4
    assert code == "ORDER_BELOW_MINIMUM"
    assert branch == "partial_child_error"


def test_multiple_rejections():
    result = parse([
        {"error": "Insufficient margin"},
        {"resting": {"oid": 101}},
        {"error": "Insufficient margin"},
        {"filled": {"oid": 102}},
        {"resting": {"oid": 103}},
    ])

    assert result[0] is False
    assert result[1] == 3
    assert result[2] == 2
    assert result[3] == [101, 102, 103]
    assert result[5] == "INSUFFICIENT_MARGIN"


def test_all_accepted():
    result = parse([
        {"resting": {"oid": 101}},
        {"filled": {"oid": 102}},
        {"resting": {"oid": 103}},
    ])

    assert result[0] is True
    assert result[1] == 3
    assert result[2] == 0
    assert result[3] == [101, 102, 103]


def test_all_rejected():
    result = parse([
        {"error": "Insufficient margin"},
        {"error": "Insufficient margin"},
    ])

    assert result[0] is False
    assert result[1] == 0
    assert result[2] == 2
    assert result[3] == []


def test_full_batch_partial_acceptance():
    statuses = [
        {"resting": {"oid": 1000 + i}}
        for i in range(200)
    ]

    rejected_indices = {0, 25, 100, 199}

    for i in rejected_indices:
        statuses[i] = {
            "error": "Order must have minimum value"
        }

    result = parse(statuses)

    assert result[0] is False
    assert result[1] == 196
    assert result[2] == 4
    assert len(set(result[3])) == 196
