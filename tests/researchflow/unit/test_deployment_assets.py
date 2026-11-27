"""Deployment assets as checked invariants.

Compose files and Dockerfiles are code that nothing else tests: a wrong
hostname, a published port that escapes loopback or a stray `COPY ./ ./` is only
found by deploying. These parse the files instead. No Docker, no network.
"""
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).parents[3]
COMPOSE = ROOT / "docker-compose.researchflow.yml"
DOCKERFILE = ROOT / "Dockerfile.researchflow"
DOCKERIGNORE = ROOT / "Dockerfile.researchflow.dockerignore"


@pytest.fixture(scope="module")
def compose() -> dict:
    return yaml.safe_load(COMPOSE.read_text(encoding="utf-8"))


@pytest.fixture(scope="module")
def dockerfile() -> str:
    return DOCKERFILE.read_text(encoding="utf-8")


def test_the_stack_starts_with_one_command(compose: dict):
    services = compose["services"]
    assert {"app", "migrate", "mysql", "redis", "qdrant"} <= set(services)
    for name in ("app", "migrate"):
        assert services[name]["build"]["dockerfile"] == "Dockerfile.researchflow"
        # A profile would take the service out of a plain `up`.
        assert "profiles" not in services[name], f"{name} must start without an extra flag"


def test_migrations_run_before_the_app(compose: dict):
    depends = compose["services"]["app"]["depends_on"]
    assert depends["migrate"]["condition"] == "service_completed_successfully"
    for backing in ("mysql", "redis", "qdrant"):
        assert depends[backing]["condition"] == "service_healthy"
        assert "healthcheck" in compose["services"][backing], f"{backing} has no healthcheck to wait on"
    assert "alembic" in " ".join(compose["services"]["migrate"]["command"])


def test_the_container_env_overrides_every_host_shaped_value(compose: dict):
    env = compose["services"]["app"]["environment"]
    # A DATABASE_URL in .env would win over MYSQL_* inside resolved_database_url().
    assert env["DATABASE_URL"] == ""
    assert env["MYSQL_HOST"] == "mysql"
    # .env's MYSQL_PORT is the host publish port; the container must use 3306.
    assert str(env["MYSQL_PORT"]) == "3306"
    assert "redis" in env["REDIS_URL"] and "127.0.0.1" not in env["REDIS_URL"]
    assert "qdrant" in env["QDRANT_URL"] and "127.0.0.1" not in env["QDRANT_URL"]
    # Loopback inside the namespace is unreachable from the published port.
    assert env["RF_HOST"] == "0.0.0.0"
    assert not env["CUSTOM_TIKTOKEN_CACHE_DIR"].startswith("D:"), "Windows path leaked into the container"
    # The browser scrapers would pip install at runtime as a non-root user.
    assert env["SCRAPER"] == "bs"


def test_migrate_and_app_agree_on_the_database(compose: dict):
    """A drifted MYSQL_HOST between them is the classic 'migrated the wrong database' bug."""
    app = compose["services"]["app"]["environment"]
    migrate = compose["services"]["migrate"]["environment"]
    for key in ("DATABASE_URL", "MYSQL_HOST", "MYSQL_PORT"):
        assert str(app[key]) == str(migrate[key]), f"{key} differs between app and migrate"


def test_nothing_is_published_beyond_loopback(compose: dict):
    """ADR-012: upstream's mounted routes have no auth."""
    for name, service in compose["services"].items():
        for published in service.get("ports", []):
            assert str(published).startswith("127.0.0.1:"), f"{name} publishes {published} to every interface"


def test_all_state_lives_in_named_volumes(compose: dict):
    """ADR-011: the Docker data disk is E:\\docker; bind mounts would escape it."""
    declared = set(compose.get("volumes") or {})
    for name, service in compose["services"].items():
        for mount in service.get("volumes", []):
            source = str(mount).split(":")[0]
            assert source in declared, f"{name} mounts {source!r}, which is not a declared named volume"


def test_the_mysql_collation_stays_pinned(compose: dict):
    """The LangGraph checkpointer compares json_extract() output; any other server
    collation raises MySQL 1267. tests/.../test_mysql_redis.py regexes this out of
    the file, so the invariant deserves to be stated, not just implied."""
    assert "--collation-server=utf8mb4_0900_ai_ci" in " ".join(compose["services"]["mysql"]["command"])


def test_the_image_installs_our_dependencies(dockerfile: str):
    """Upstream's Dockerfile installs only requirements.txt -- the reason this file exists."""
    assert "requirements-researchflow.txt" in dockerfile
    assert "python:3.11" in dockerfile, "the tested baseline is 3.11, not upstream's 3.12"


def test_the_image_cannot_contain_the_env_file(dockerfile: str):
    copies = [line for line in dockerfile.splitlines() if line.strip().startswith("COPY")]
    assert copies
    for line in copies:
        assert ".env" not in line
        assert not line.split()[1].rstrip("/") in (".", "./"), f"wildcard copy would include .env: {line}"
    assert ".env" in DOCKERIGNORE.read_text(encoding="utf-8")


def test_the_image_runs_as_a_non_root_single_process(dockerfile: str):
    assert "USER rf" in dockerfile
    # InProcessTaskRunner, recover_orphans() and the SSE publisher assume one
    # process. Instructions only -- the comments say "never add --workers".
    instructions = [line for line in dockerfile.splitlines() if not line.strip().startswith("#")]
    assert "--workers" not in "\n".join(instructions)


def test_the_upstream_static_mount_is_satisfied(dockerfile: str):
    """backend/server/app.py mounts frontend/static with check_dir=True at import
    time, so a missing directory breaks the import, not just the UI."""
    assert "COPY frontend/" in dockerfile
