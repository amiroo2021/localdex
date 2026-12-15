import paths


def test_capability_paths(tmp_path, monkeypatch):
    monkeypatch.setattr(
        paths, "installation_root", lambda: tmp_path
    )

    plugins = tmp_path / "plugins"
    goldenfib = plugins / "backtest" / "GoldenFib"

    assert paths.plugins_dir() == plugins
    assert paths.trade_plugin_dir() == plugins / "trade"
    assert paths.tradespot_plugin_dir() == plugins / "tradespot"
    assert paths.backtest_plugin_dir() == plugins / "backtest"
    assert paths.goldenfib_dir() == goldenfib
    assert paths.goldenfib_data_dir() == goldenfib / "data"
    assert paths.goldenfib_outputs_dir() == goldenfib / "outputs"
    assert paths.goldenfib_jobs_dir() == goldenfib / "jobs"

    assert not plugins.exists()


def test_goldenfib_symlink_rejected(tmp_path, monkeypatch):
    import pytest

    monkeypatch.setattr(
        paths, "installation_root", lambda: tmp_path
    )

    parent = tmp_path / "plugins" / "backtest"
    parent.mkdir(parents=True)

    target = tmp_path / "other"
    target.mkdir()

    (parent / "GoldenFib").symlink_to(
        target, target_is_directory=True
    )

    with pytest.raises(ValueError, match="SYMLINK_PATH_REJECTED"):
        paths.goldenfib_data_dir()


def test_invalid_plugin_component():
    import pytest

    with pytest.raises(ValueError):
        paths.plugin_dir("../outside")
