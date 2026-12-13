import pytest

import paths
from plugins.trade.agents import x_lighter_agent as lighter


@pytest.fixture
def ledger(tmp_path, monkeypatch):
    monkeypatch.setattr(
        paths, "installation_root", lambda: tmp_path
    )
    return lighter._LighterQuotaLedger(
        "0x305b1234"
    )


def test_release_only_own_reservation(ledger):
    ledger.reserve(10, reservation_id="A")
    ledger.reserve(20, reservation_id="B")

    assert ledger.used_in_window() == 30

    ledger.release(10, reservation_id="A")
    assert ledger.used_in_window() == 20

    ledger.release(10, reservation_id="A")
    assert ledger.used_in_window() == 20


def test_unknown_identity_cannot_release(ledger):
    ledger.reserve(10, reservation_id="A")
    ledger.release(100, reservation_id="unknown")

    assert ledger.used_in_window() == 10


def test_legacy_release_cannot_touch_owned(ledger):
    ledger.reserve(10, reservation_id="A")
    ledger.reserve(5)

    ledger.release(100)

    assert ledger.used_in_window() == 10


def test_duplicate_reservation_refused(ledger):
    ledger.reserve(10, reservation_id="A")

    with pytest.raises(
        lighter._LighterQuotaLedgerUnavailable
    ):
        ledger.reserve(10, reservation_id="A")

    assert ledger.used_in_window() == 10


def test_shared_ledger_ceiling(ledger):
    ledger.reserve(
        8, ceiling=10, reservation_id="A"
    )

    with pytest.raises(
        lighter._LighterQuotaLedgerUnavailable
    ):
        ledger.reserve(
            3, ceiling=10, reservation_id="B"
        )

    assert ledger.used_in_window() == 8


def test_separate_instances_share_ownership(ledger):
    other = lighter._LighterQuotaLedger(
        ledger.l1_address
    )

    ledger.reserve(10, reservation_id="A")
    other.reserve(20, reservation_id="B")

    ledger.release(10, reservation_id="A")

    assert other.used_in_window() == 20


def test_remaining_hint_without_ceiling(ledger):
    hint = max(
        10, lighter.LIGHTER_VOLUME_QUOTA_FLOOR + 1
    )

    with pytest.raises(
        lighter._LighterQuotaLedgerUnavailable
    ):
        ledger.reserve(
            hint + 1,
            remaining_hint=hint,
            reservation_id="A",
        )


def test_corrupt_ledger_not_reported_empty(ledger):
    ledger.reserve(1, reservation_id="A")

    ledger.path.write_text("invalid JSON")

    with pytest.raises(
        lighter._LighterQuotaLedgerUnavailable
    ):
        ledger.used_in_window()
