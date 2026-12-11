"""Every backend module must import under the declared minimum interpreter (3.13).

Python 3.14 defers annotation evaluation, so a forward reference that works on
3.14 raises NameError on 3.13. The pytest process here may itself be 3.14, so
the check runs in a FRESH child started through uv on the pinned 3.13. A missing
uv or a missing 3.13 interpreter FAILS the test; it never skips.
"""
import os
import pathlib
import shutil
import subprocess
import tempfile

ROOT = pathlib.Path(__file__).resolve().parents[1]

_IMPORT_ALL = (
    "import importlib, pkgutil, sys, pullbackup, pullbackup.main\n"
    "assert sys.version_info[:2] == (3, 13), sys.version\n"
    "failed = []\n"
    "for m in pkgutil.walk_packages(pullbackup.__path__, 'pullbackup.'):\n"
    "    try:\n"
    "        importlib.import_module(m.name)\n"
    "    except BaseException as e:\n"
    "        failed.append(m.name + ': ' + type(e).__name__ + ': ' + str(e))\n"
    "print('\\n'.join(failed))\n"
    "sys.exit(1 if failed else 0)\n"
)


def _uv() -> str:
    uv = shutil.which("uv")
    assert uv, "uv is required to run the minimum-interpreter check (never skipped)"
    return uv


def _env(data_dir: str) -> dict:
    env = dict(os.environ)
    env["PULLBACKUP_DATA_DIR"] = data_dir
    env.setdefault("PULLBACKUP_HTTP_BASIC_USERNAME", "ci-user")
    env.setdefault("PULLBACKUP_HTTP_BASIC_PASSWORD", "ci-pass")
    for key in ("PULLBACKUP_SESSION_SECRET", "PULLBACK_SESSION_SECRET"):
        env.pop(key, None)
    return env


def _run(args, data_dir):
    return subprocess.run(
        [_uv(), "run", *args], cwd=ROOT, env=_env(data_dir),
        capture_output=True, text=True, timeout=600,
    )


def test_backend_pin_is_313():
    assert (ROOT / "backend" / ".python-version").read_text().strip() == "3.13"


def test_uv_root_project_backend_honours_pin():
    with tempfile.TemporaryDirectory() as data:
        r = _run(["--project", "backend", "--locked", "python", "--version"], data)
    assert r.returncode == 0, r.stdout + r.stderr
    assert r.stdout.strip().startswith("Python 3.13."), r.stdout + r.stderr


def test_all_modules_import_on_minimum_python_in_fresh_subprocess():
    with tempfile.TemporaryDirectory() as data:
        r = _run(
            ["--python", "3.13", "--project", "backend", "--locked",
             "python", "-c", _IMPORT_ALL], data)
    assert r.returncode == 0, (
        "import under 3.13 failed:\n" + r.stdout + "\n" + r.stderr)
