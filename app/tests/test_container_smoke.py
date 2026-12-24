import base64
import hashlib
import hmac
import json
import os
import subprocess
import time
import urllib.error
import urllib.request
from pathlib import Path
from uuid import uuid4

import pytest

from running_drafts.migrations import MIGRATION_HEAD

APP_DIRECTORY = Path(__file__).parents[1]
RUN_CONTAINER_TESTS = os.environ.get("RUN_CONTAINER_TESTS") == "1"


def request_json(
    url: str,
    *,
    expected_status: int = 200,
    method: str = "GET",
    headers: dict[str, str] | None = None,
) -> dict[str, str]:
    request = urllib.request.Request(url, method=method, headers=headers or {})
    try:
        with urllib.request.urlopen(request, timeout=2) as response:
            assert response.status == expected_status
            return json.load(response)
    except urllib.error.HTTPError as error:
        assert error.status == expected_status
        return json.load(error)


def last_json_event(output: str) -> dict[str, object]:
    for line in reversed(output.splitlines()):
        if line.startswith("{"):
            return json.loads(line)
    raise AssertionError(f"no structured event in command output: {output}")


@pytest.mark.container
@pytest.mark.skipif(not RUN_CONTAINER_TESTS, reason="set RUN_CONTAINER_TESTS=1")
def test_compose_migrates_serves_controls_and_restarts() -> None:
    project = f"running_drafts_smoke_{uuid4().hex[:12]}"
    environment = os.environ | {
        "COMPOSE_PROJECT_NAME": project,
        "API_PORT": "0",
        "APP_ENV": "development",
        "ALLOWED_ORIGINS": json.dumps(["http://localhost:5173"]),
        "PUBLIC_EDITOR_URL": "http://localhost:5173",
        "SESSION_COOKIE_SECURE": "false",
        "TEST_CONTROL_BOOTSTRAP_CREDENTIAL": "container-bootstrap",
        "TEST_CONTROL_DERIVATION_KEY": "container-derivation",
        "DATABASE_MIN_FREE_BYTES": "0",
        "DOWNLOAD_STAGING_DIRECTORY": "/staging",
        "STAGING_MIN_FREE_BYTES": "0",
        "MAX_TRANSPORT_FRAME_BYTES": "2097152",
        "ACCOUNT_REQUESTS_PER_MINUTE": "30000",
        "ACCOUNT_REQUEST_BURST": "15000",
        "PROCESS_REQUESTS_PER_MINUTE": "600000",
        "PROCESS_REQUEST_BURST": "60000",
        "MAX_ACCOUNT_CONCURRENT_FRAME_UPLOADS": "200",
        "MAX_PROCESS_CONCURRENT_FRAME_UPLOADS": "1600",
        "MAX_STAGED_DOWNLOAD_FILES": "200",
    }

    def compose(*arguments: str, check: bool = True) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            ["docker", "compose", *arguments],
            cwd=APP_DIRECTORY,
            env=environment,
            text=True,
            capture_output=True,
            check=check,
        )

    def wait_for(url: str, expected_status: int = 200) -> dict[str, str]:
        deadline = time.monotonic() + 30
        last_error: Exception | None = None
        while time.monotonic() < deadline:
            try:
                return request_json(url, expected_status=expected_status)
            except (AssertionError, OSError, ValueError) as error:
                last_error = error
                time.sleep(0.25)
        raise AssertionError(f"timed out waiting for {url}") from last_error

    def api_base_url() -> str:
        published = compose("port", "api", "8000").stdout.strip()
        port = int(published.rsplit(":", 1)[1])
        return f"http://127.0.0.1:{port}"

    def control_headers(base_url: str) -> dict[str, str]:
        challenge = request_json(
            f"{base_url}/api/v1/test-control/challenge",
            headers={"Authorization": "Bearer container-bootstrap"},
        )
        assert challenge["derivation"] == "hmac-sha256"
        assert challenge["context"] == "running-drafts:test-control:v1:"
        challenge_bytes = base64.urlsafe_b64decode(challenge["challenge"] + "==")
        token = base64.urlsafe_b64encode(
            hmac.new(
                b"container-derivation",
                b"running-drafts:test-control:v1:" + challenge_bytes,
                hashlib.sha256,
            ).digest()
        ).rstrip(b"=").decode("ascii")
        return {"X-Test-Control": token}

    try:
        migrated = compose("run", "--rm", "--build", "db-admin", "migrate")
        compose("up", "-d", "--build", "api")
        identity = compose("exec", "-T", "api", "id", "-u")
        base_url = api_base_url()

        assert last_json_event(migrated.stdout)["schema_version"] == MIGRATION_HEAD
        assert identity.stdout.strip() == "1000"
        try:
            assert wait_for(f"{base_url}/health/live") == {"status": "ok"}
        except AssertionError as error:
            logs = compose("logs", "api", check=False)
            raise AssertionError(
                f"API failed to become live\nstdout:\n{logs.stdout}\nstderr:\n{logs.stderr}"
            ) from error
        assert wait_for(f"{base_url}/health/ready") == {"status": "ok"}
        headers = control_headers(base_url)
        assert request_json(
            f"{base_url}/api/v1/test-control/reset",
            method="POST",
            headers=headers,
        ) == {"status": "reset"}
        created = request_json(
            f"{base_url}/api/v1/test-control/create",
            method="POST",
            headers=headers,
        )
        assert created["status"] == "created"

        compose("restart", "api")
        base_url = api_base_url()
        assert wait_for(f"{base_url}/health/ready") == {"status": "ok"}
        assert request_json(
            f"{base_url}/api/v1/test-control/reset",
            expected_status=401,
            method="POST",
            headers=headers,
        )["code"] == "authentication_required"
        assert request_json(
            f"{base_url}/api/v1/test-control/reset",
            method="POST",
            headers=control_headers(base_url),
        ) == {"status": "reset"}
    finally:
        compose("down", "-v", "--remove-orphans", check=False)


@pytest.mark.container
@pytest.mark.skipif(not RUN_CONTAINER_TESTS, reason="set RUN_CONTAINER_TESTS=1")
def test_make_image_builds_the_api_runtime() -> None:
    image_tag = f"test-{uuid4().hex[:12]}"
    image = f"running-drafts-backend:{image_tag}"
    try:
        build = subprocess.run(
            ["make", f"IMAGE_TAG={image_tag}", "image"],
            cwd=APP_DIRECTORY,
            text=True,
            capture_output=True,
            check=False,
        )
        assert build.returncode == 0, build.stderr

        configuration = subprocess.run(
            [
                "docker",
                "image",
                "inspect",
                image,
                "--format",
                "{{json .Config.Cmd}} {{json .Config.User}}",
            ],
            text=True,
            capture_output=True,
            check=False,
        )
        assert configuration.returncode == 0, configuration.stderr
        assert configuration.stdout.strip() == '["serve"] "running-drafts"'
    finally:
        subprocess.run(
            ["docker", "image", "rm", image],
            text=True,
            capture_output=True,
            check=False,
        )
