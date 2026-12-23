from pathlib import Path

from types import SimpleNamespace

import pyinfra.api.config as config


def test_check_require_packages_ignores_comments_and_blank_lines(tmp_path: Path, monkeypatch):
    requirements = tmp_path / "requirements.txt"
    requirements.write_text("# comment\n\npyinfra\n", encoding="utf-8")
    monkeypatch.setattr(config, "state", SimpleNamespace(cwd=str(tmp_path)))

    config.check_require_packages(requirements.name)
