"""Run the actual entrypoints only in synthetic worktrees with no daemon, Git or HTTP access."""
from __future__ import annotations

import io
import json
import os
import shutil
import sqlite3
import subprocess
import tarfile
from pathlib import Path

import pytest

from scripts import verify_deployment as check


ROOT = Path(__file__).resolve().parents[2]
BASH = r"""
set -e
docker() {
  echo "docker $*" >> "$LOGFILE"
  if [[ "$*" == *"$FAIL_STEP"* ]]; then return 9; fi
  if [[ "$*" == 'compose ps --status running '* && "$RUNNING" == 1 ]]; then echo vidharbor; fi
}
git() { echo "git $*" >> "$LOGFILE"; return 9; }
curl() { echo unexpected-http >> "$LOGFILE"; return 9; }
if [[ "$FAIL_STEP" == tar ]]; then
  tar() { echo partial > "$3"; return 9; }
fi
source ./deploy.sh "$1"
"""
POWERSHELL = r"""
function docker {
    Add-Content -Path $env:LOGFILE -Value "docker $args" -Encoding ASCII
    $global:LASTEXITCODE = 0
    if ("$args".Contains($env:FAIL_STEP)) { $global:LASTEXITCODE = 9; return }
    if ("$args" -like 'compose ps --status running *' -and $env:RUNNING -eq '1') { 'vidharbor' }
}
function git {
    Add-Content -Path $env:LOGFILE -Value "git $args" -Encoding ASCII
    $global:LASTEXITCODE = 9
}
function Invoke-RestMethod {
    Add-Content -Path $env:LOGFILE -Value 'unexpected-http' -Encoding ASCII
    throw 'Unexpected HTTP request'
}
if ($env:FAIL_STEP -eq 'tar') {
    function tar { Set-Content -LiteralPath $args[2] -Value 'partial'; $global:LASTEXITCODE = 9 }
}
& ./deploy.ps1 $args[0]
if (-not $?) { exit 1 }
"""


@pytest.fixture(params=["bash", "powershell"])
def deploy(request, tmp_path):
    script = "deploy.sh" if request.param == "bash" else "deploy.ps1"
    shutil.copyfile(ROOT / script, tmp_path / script)
    (tmp_path / "docker-compose.yml").touch()
    (tmp_path / "backend").mkdir()
    (tmp_path / "backend/pyproject.toml").write_text('version = "1.2.3"\n')
    (tmp_path / "tools/dtk/.git").mkdir(parents=True)
    (tmp_path / "tools/dtk/.env").write_text("DTK_VIDHARBOR_KEY=fixture-key\n")
    if request.param == "bash":
        exe = shutil.which("bash")
        if os.name == "nt":
            sh = shutil.which("sh")
            exe = Path(sh).with_name("bash.exe") if sh else None
        if not exe or not Path(exe).exists():
            pytest.skip("Bash unavailable")
        (tmp_path / "run.sh").write_text(BASH, newline="\n")
        invocation = [exe, "--norc", "--noprofile", "run.sh"]
    else:
        exe = shutil.which("pwsh") or shutil.which("powershell")
        if not exe:
            pytest.skip("PowerShell unavailable")
        (tmp_path / "run.ps1").write_text(POWERSHELL)
        invocation = [exe, "-NoProfile", "-NonInteractive", "-File", "run.ps1"]

    def run(command="up", *, running=True, fail_step="no-failure", managed=False, **env):
        log = tmp_path / "calls.log"
        log.write_text("")
        child_env = {k: v for k, v in os.environ.items() if k.upper() in {
            "SYSTEMROOT", "WINDIR", "COMSPEC", "PATH", "PATHEXT", "TEMP", "TMP", "LANG",
        }}
        child_env.update(GPU="cpu", HOME=str(tmp_path), LOGFILE=log.as_posix(), FAIL_STEP=fail_step, RUNNING=str(int(running)),
                         WITH_EVIL0CTAL=str(int(managed)), **env)
        result = subprocess.run(
            [*invocation, command], cwd=tmp_path, env=child_env, timeout=30, capture_output=True,
        )
        calls = log.read_text()
        assert "unexpected-http" not in calls
        assert "fixture-key" not in calls and b"fixture-key" not in result.stdout + result.stderr
        assert (result.returncode == 0) == (fail_step == "no-failure"), (calls, result.stdout, result.stderr)
        return calls

    return run


def test_environment_disables_dtk_even_on_first_start(deploy, tmp_path):
    for _ in range(2):
        calls = deploy()
        assert "dtk" not in calls
        assert "up -d --build --wait" in calls
        assert "verify_deployment.py 1.2.3 standalone" in calls
        assert "docker-compose.evil0ctal.yml" not in (tmp_path / ".env").read_text(encoding="utf-8")
    assert "dtk" not in deploy("down")


def test_preserve_custom_configuration_across_runs(deploy, tmp_path):
    config = tmp_path / ".env"
    config.write_text("WITH_EVIL0CTAL=1\n# 中文\nEVIL0CTAL_BASE_URL=http://fixture.invalid", encoding="utf-8")
    for _ in range(2):
        calls = deploy()
        assert "1.2.3 external" in calls and "dtk" not in calls
        data = config.read_text(encoding="utf-8")
        assert "# 中文\nEVIL0CTAL_BASE_URL=http://fixture.invalid\n" in data
        assert data.count("COMPOSE_FILE=") == 1


def test_failed_managed_start_never_removes_volumes(deploy):
    for _ in range(2):
        calls = deploy(managed=True, fail_step="--profile browser up")
        assert "--profile browser up" in calls
        assert "down" not in calls and "volume" not in calls and "compose up" not in calls


def test_managed_and_explicit_target_modes(deploy):
    assert "1.2.3 managed" in deploy(managed=True)
    assert "1.2.3 external" in deploy(EVIL0CTAL_BASE_URL="http://fixture.invalid")


def test_failed_update_does_not_deploy_old_code(deploy, tmp_path):
    (tmp_path / ".git").mkdir()
    calls = deploy("update", fail_step="pull")
    assert "git pull --ff-only" in calls and "compose up" not in calls


@pytest.mark.parametrize("step", ["compose up", "compose exec"])
def test_unready_or_unverified_service_fails_deploy(deploy, step):
    assert step in deploy(fail_step=step)


def test_failed_archive_restores_running_service(deploy, tmp_path):
    calls = deploy("backup", fail_step="tar")
    assert "compose stop" in calls and "compose start" in calls
    assert not list((tmp_path / "backup").iterdir())


@pytest.mark.parametrize("running", [False, True])
def test_verified_backup_handles_stopped_service_and_failed_recovery(deploy, tmp_path, running):
    (tmp_path / "data").mkdir()
    db = sqlite3.connect(tmp_path / "data/vidharbor.db")
    db.execute("CREATE TABLE sentinel (id INTEGER)")
    db.close()
    library = tmp_path / "library"
    (library / ".tmp").mkdir(parents=True)
    (library / ".tmp/work").write_text("incomplete")
    (library / "sample.mp4").write_bytes(b"sample")
    calls = deploy("backup", running=running, fail_step="compose start" if running else "no-failure")
    assert ("compose stop" in calls) == ("compose start" in calls) == running
    archive, = (tmp_path / "backup").glob("*.tar.gz")
    with tarfile.open(archive) as tar:
        assert "library/.tmp/work" not in tar.getnames()
        assert tar.extractfile("library/sample.mp4").read() == b"sample"
        restored = tmp_path / "restored.db"
        restored.write_bytes(tar.extractfile("data/vidharbor.db").read())
    db = sqlite3.connect(restored)
    assert db.execute("SELECT count(*) FROM sentinel").fetchone() == (0,)
    db.close()


@pytest.mark.parametrize("health", [{"ok": False, "version": "1"}, {"ok": True, "version": "0"}])
def test_version_check_rejects_wrong_service(monkeypatch, health):
    monkeypatch.setattr(check, "_request", lambda _: health)
    with pytest.raises(RuntimeError):
        check.verify("1", "standalone")


def test_only_missing_managed_key_is_bootstrapped(monkeypatch):
    fallback = {"enabled": True, "base_url": check.INTERNAL_URL, "api_key_set": False}
    writes = []

    def request(path, body=None):
        if path == "health":
            return {"ok": True, "version": "1"}
        if body:
            writes.append(body)
            fallback["api_key_set"] = True
        return {"settings": {"evil0ctal": fallback}}

    monkeypatch.setattr(check, "_request", request)
    monkeypatch.setenv("VIDHARBOR_EVIL0CTAL__BASE_URL", check.INTERNAL_URL)
    check.verify("1", "managed", "generated")
    check.verify("1", "managed", "other")
    monkeypatch.setenv("VIDHARBOR_EVIL0CTAL__BASE_URL", "http://custom.invalid")
    with pytest.raises(RuntimeError, match="Web override"):
        check.verify("1", "external")
    fallback.update(base_url="http://custom.invalid", api_key_set=False)
    check.verify("1", "external", "generated")
    assert writes == [{"evil0ctal": {"api_key": "generated"}}]


def test_verify_against_loopback_with_authenticated_settings(monkeypatch):
    requests = []

    class Client:
        def open(self, request, timeout):
            assert request.full_url.startswith("http://127.0.0.1:8666/api/")
            assert timeout > 0
            requests.append((request.get_method(), request.selector))
            if request.selector == "/api/health":
                return io.BytesIO(b'{"ok":true,"version":"1"}')
            if request.selector == "/api/auth/session":
                assert json.loads(request.data) == {"token": "测试"}
                return io.BytesIO(b'{"authenticated":true}')
            return io.BytesIO(b'{"settings":{"evil0ctal":{"enabled":false}}}')

    monkeypatch.setattr(check, "build_opener", lambda *_: Client())
    monkeypatch.setenv("VIDHARBOR_TOKEN", "测试")
    check.verify("1", "managed")
    assert requests == [("GET", "/api/health"), ("POST", "/api/auth/session"), ("GET", "/api/settings")]
