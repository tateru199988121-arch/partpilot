"""Deployment checks that also run without a Docker daemon."""
from pathlib import Path
import re

ROOT = Path(__file__).resolve().parents[1]


def test_deployment_has_supported_runtime_non_root_and_health():
    """The image uses a supported runtime, least-privilege user, and the live health endpoint."""
    recipe = (ROOT / "Dockerfile").read_text()
    assert re.search(r"^FROM python:3\.12-slim", recipe, re.M)
    assert re.search(r"^USER (?!root|0)\S+", recipe, re.M)
    assert re.search(r"^HEALTHCHECK .*127\.0\.0\.1:18765/health", recipe, re.M)
    requirements = (ROOT / "requirements.txt").read_text()
    assert not re.search(r"^(openai|pytest|ruff|mypy)==", requirements, re.M)


def test_ci_runs_quality_gates():
    """CI must run lint, type checks, and a nonzero coverage floor under Python 3.12."""
    workflow = (ROOT / ".github/workflows/test.yml").read_text()
    assert 'python-version: "3.12"' in workflow
    assert "ruff check" in workflow and "mypy" in workflow
    assert re.search(r"--cov-fail-under(?:=| )([1-9]\d*)", workflow)
