"""Run the shared V2 stage with the offline flag stated either way."""

from src import editorial_v2
from tests.test_editorial_v2 import stage as _stage


def _run(monkeypatch, offline, args, kwargs):
    real = editorial_v2.run_editorial_preparation

    def run(*run_args, **options):
        return real(*run_args, **{**options, "offline": offline})

    with monkeypatch.context() as patch:
        patch.setattr(editorial_v2, "run_editorial_preparation", run)
        return _stage(monkeypatch, *args, **kwargs)


def stage(monkeypatch, *args, **kwargs):
    """Recorded replies only, without spending controls."""
    return _run(monkeypatch, True, args, kwargs)


def metered_stage(monkeypatch, *args, **kwargs):
    """The production path, which always meters."""
    return _run(monkeypatch, False, args, kwargs)
