"""Check the packaged Pkl package the way a consumer resolves it.

Pkl fetches the package's metadata file (name@version, no extension) first,
follows the packageZipUrl it lists, and then loads modules out of that zip.
Serving a release-style tree over HTTP reproduces that chain, so a missing
asset or a broken import fails here rather than after the release is published.
"""

from __future__ import annotations

import functools
import http.server
import shutil
import subprocess
import threading
import zipfile
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parent.parent

# Pkl asks for the package on one host and for the zip it names on another, so
# the checks redirect both at the local server.
PACKAGE_HOST = "hk-config.test"
GITHUB_RELEASE = "https://github.com/nnutter/hk-config/releases/download/"

# One entry per builtin: the Pkl expression for the command a consumer must end
# up with, and that command. String commands and Command objects read back
# differently, so each entry spells out its own expression.
BUILTINS = {
    "api_linter": (
        'steps["api_linter"].check.command.argv.join(" ")',
        "api-linter --set-exit-status {{files}}",
    ),
    "mdlint": (
        'steps["mdlint"].check.command',
        "mdlint format --check {{files}} && mdlint check --no-fix {{files}}",
    ),
    "go_imports": (
        'List(steps["go_imports"].check_list_files.command, steps["go_imports"].check_diff.command, steps["go_imports"].fix.command).join("\\n")',
        """\
FILES=$(goimports -local "$(go list -m)" -l {{files}})
if [ -n "$FILES" ]; then
echo "$FILES"
exit 1
fi
DIFF=$(goimports -local "$(go list -m)" -d {{files}})
if [ -n "$DIFF" ]; then
echo "$DIFF"
exit 1
fi
goimports -local "$(go list -m)" -w {{files}}""",
    ),
    "constable": (
        'steps["constable"].fix.command.argv.join(" ")',
        "constable -fix -sumtype.default-signifies-exhaustive=false -sumtype.include-shared-interfaces ./...",
    ),
    "go_sec": (
        'steps["go_sec"].check.command',
        "gosec -severity high -quiet -exclude-dir=.dagger ./...",
    ),
    "go_generate": (
        'steps["go_generate"].fix.command.argv.join(" ")',
        "go generate ./...",
    ),
    "gohawk": (
        'steps["gohawk"].check.command.argv.join(" ")',
        "gohawk ./...",
    ),
    "skills_ref": (
        'steps["skills_ref"].check.command',
        """\
status=0
for file in {{files}}; do
agentskills validate "$(dirname "$file")" || status=1
done
exit $status""",
    ),
    "timber_check": (
        'steps["timber_check"].check.command',
        """\
set -- check
if [ -n "${CI+x}" ]; then
  set -- "$@" --ci
fi

if [ -n "${GITHUB_BASE_REF:-}" ]; then
  case "${GITHUB_REF:-}" in
    refs/pull/*/merge)
      set -- "$@" HEAD^1..HEAD^2
      ;;
    *)
      base=""
      for ref in "refs/remotes/origin/${GITHUB_BASE_REF}" "refs/heads/${GITHUB_BASE_REF}"; do
        if git rev-parse --verify --quiet "${ref}^{commit}" >/dev/null; then
          base=$ref
          break
        fi
      done
      if [ -z "$base" ]; then
        matches=$(git for-each-ref --format='%(refname)' "refs/remotes/*/${GITHUB_BASE_REF}")
        if [ -n "$matches" ] && [ "$(printf '%s\\n' "$matches" | wc -l)" -eq 1 ]; then
          base=$matches
        fi
      fi
      if [ -z "$base" ]; then
        printf 'timber_check: cannot resolve GITHUB_BASE_REF %s\\n' "$GITHUB_BASE_REF" >&2
        exit 1
      fi
      set -- "$@" "${base}..HEAD"
      ;;
  esac
fi
timber "$@"
""".rstrip(),
    ),
    "timber_commit_msg": (
        'steps["timber_commit_msg"].fix.command.argv.join(" ")',
        "timber review commit-msg {{commit_msg_file}}",
    ),
}


# One entry per hook-template check: the Pkl expression to read back and the
# value it must produce. The expressions are booleans and short renderings, so
# a failure names the behaviour rather than a block of configuration.
HOOKS = {
    "check runs the default steps": (
        'Hooks.check(List()).steps.containsKey("mdlint")',
        "true",
    ),
    "check validates commit messages ahead of upstream": (
        'Hooks.check(List()).steps.containsKey("timber_check")',
        "true",
    ),
    "fix skips the commit check": (
        'Hooks.fix(List()).steps.containsKey("timber_check")',
        "false",
    ),
    "pre-commit skips the commit check": (
        'Hooks.preCommit(List()).steps.containsKey("timber_check")',
        "false",
    ),
    "defaults leave the groups out": (
        'Hooks.check(List()).steps.containsKey("skills_ref")',
        "false",
    ),
    "a group adds its steps": (
        'Hooks.check(List("agentskills")).steps.containsKey("skills_ref")',
        "true",
    ),
    "the proto group checks protos": (
        'Hooks.check(List("proto")).steps.containsKey("api_linter_buf")',
        "true",
    ),
    "the proto group's readers wait for its formatter": (
        'Hooks.fix(List("proto")).steps["api_linter_buf"].depends',
        'List("buf_format")',
    ),
    "fix orders a group": (
        'Hooks.fix(List("go")).steps["constable"].depends',
        'List("go_fix")',
    ),
    "a group generates before it formats": (
        'Hooks.fix(List("go")).steps["go_imports"].depends',
        'List("go_generate")',
    ),
    "a group's generator has no order": (
        'Hooks.fix(List("go")).steps["go_generate"].depends',
        "List()",
    ),
    "a group's readers wait for its last fixer": (
        'Hooks.fix(List("go")).steps["go_sec"].depends',
        'List("gomod_tidy")',
    ),
    "a group's readers do not wait for each other": (
        'Hooks.fix(List("go")).steps["gohawk"].depends',
        'List("gomod_tidy")',
    ),
    "a group without fixers has no order": (
        'Hooks.fix(List("agentskills")).steps["skills_ref"].depends',
        "List()",
    ),
    "check does not order a group": (
        'Hooks.check(List("go")).steps["constable"].depends',
        "List()",
    ),
    "defaults fan out after whitespace": (
        'Hooks.fix(List()).steps["mdlint"].depends',
        'List("trailing_whitespace")',
    ),
    "pkl waits for its formatter": (
        'Hooks.fix(List()).steps["pkl"].depends',
        'List("pkl_format")',
    ),
    "defaults lint the workflows with arbitre": (
        'Hooks.check(List()).steps["arbitre"].check.command.argv.join(" ")',
        "arbitre --format sarif {{files}}",
    ),
    "the secrets scan waits for the last default fixer": (
        'Hooks.fix(List()).steps["betterleaks"].depends',
        'List("arbitre")',
    ),
    "fix scans the files for secrets": (
        'Hooks.fix(List()).steps["betterleaks"].check.command.argv.join(" ")',
        "betterleaks fs --log-level=warn --redact --no-banner -- {{files}}",
    ),
    "pre-commit scans the staged files for secrets": (
        'Hooks.preCommit(List()).steps["betterleaks"].check.command.argv.join(" ")',
        "betterleaks fs --log-level=warn --redact --no-banner -- {{files}}",
    ),
    "pre-commit orders ts-backend": (
        'Hooks.preCommit(List("ts-backend")).steps["tsc"].depends',
        'List("ox_lint_backend")',
    ),
    "json formats with oxfmt": (
        'Hooks.check(List("json")).steps.containsKey("oxfmt_json")',
        "true",
    ),
    "commit-msg adds the change id": (
        'Hooks.commitMsg().steps.containsKey("change-id")',
        "true",
    ),
    "all exposes every hook": (
        'List("check", "fix", "pre-commit", "commit-msg").fold(true, (ok, name) -> ok && Hooks.all(List("go")).containsKey(name))',
        "true",
    ),
}


class Package:
    """The packaged artifacts, named the way a consumer names them."""

    def __init__(self, dist: Path) -> None:
        self.zip = min(dist.glob("*.zip"))
        self.name, _, self.version = self.zip.stem.partition("@")
        self.metadata = dist / self.zip.stem
        assert self.version, f"unexpected package name: {self.zip.name}"
        assert self.metadata.is_file(), f"no metadata file next to {self.zip.name}"
        with zipfile.ZipFile(self.zip) as archive:
            self.modules = archive.namelist()
        assert {"Builtins.pkl", "Config.pkl", "Hooks.pkl"} <= set(self.modules), (
            self.modules
        )


@pytest.fixture(scope="session")
def package(tmp_path_factory: pytest.TempPathFactory) -> Package:
    """Build the package, so the test never asserts on a stale artifact."""
    dist = tmp_path_factory.mktemp("dist")
    subprocess.run(
        ["pkl", "project", "package", "--output-path", str(dist)],
        cwd=REPO,
        check=True,
    )
    return Package(dist)


@pytest.fixture(scope="session")
def release(package: Package, tmp_path_factory: pytest.TempPathFactory):
    """Serve the package in the layout a GitHub release uses."""
    root = tmp_path_factory.mktemp("release")
    (root / f"v{package.version}").mkdir()
    shutil.copy(package.metadata, root / package.metadata.name)
    shutil.copy(package.zip, root / f"v{package.version}" / package.zip.name)

    class Quiet(http.server.SimpleHTTPRequestHandler):
        def log_message(self, format: str, *args: object) -> None:
            pass

    server = http.server.ThreadingHTTPServer(
        ("127.0.0.1", 0), functools.partial(Quiet, directory=str(root))
    )
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        yield f"http://127.0.0.1:{server.server_address[1]}/"
    finally:
        server.shutdown()
        server.server_close()


@pytest.fixture(scope="session")
def pkl_cache(tmp_path_factory: pytest.TempPathFactory) -> Path:
    """A fresh cache that lives for one test session.

    Starting empty means no test evaluates a package cached by an earlier session,
    while reusing it within the session fetches the fixed upstream hk release once
    instead of once per test case.
    """
    return tmp_path_factory.mktemp("pkl-cache")


def pkl_eval(
    release: str, cache: Path, work: Path, *args: str
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [
            "pkl",
            "eval",
            *args,
            f"--cache-dir={cache}",
            "--allowed-resources=.*",
            f"--http-rewrite=https://{PACKAGE_HOST}/={release}",
            f"--http-rewrite={GITHUB_RELEASE}={release}",
        ],
        cwd=work,
        check=False,
        capture_output=True,
        text=True,
    )


@pytest.mark.parametrize(
    ("step", "expression", "expected_command"),
    [(name, *spec) for name, spec in BUILTINS.items()],
)
def test_consumer_resolves_builtin(
    package: Package,
    release: str,
    pkl_cache: Path,
    tmp_path: Path,
    step: str,
    expression: str,
    expected_command: str,
) -> None:
    """A consumer amends Config.pkl and assigns the builtin as a step.

    The step goes into `steps` only to read its command back; a commit-message
    step belongs in another hook, which this test does not exercise.
    """
    uri = f"package://{PACKAGE_HOST}/{package.name}@{package.version}"
    consumer = tmp_path / "hk.pkl"
    consumer.write_text(
        f'''amends "{uri}#/Config.pkl"

import "{uri}#/Builtins.pkl" as Extra

steps {{
  ["{step}"] = Extra.{step}
}}
'''
    )
    result = pkl_eval(release, pkl_cache, tmp_path, str(consumer), "-x", expression)
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == expected_command


def hooks_consumer(package: Package, work: Path) -> Path:
    """A consumer config that imports the packaged hooks module."""
    uri = f"package://{PACKAGE_HOST}/{package.name}@{package.version}"
    consumer = work / "hk.pkl"
    consumer.write_text(
        f'''amends "{uri}#/Config.pkl"

import "{uri}#/Hooks.pkl" as Hooks
'''
    )
    return consumer


@pytest.mark.parametrize(
    ("expression", "expected"),
    list(HOOKS.values()),
    ids=list(HOOKS),
)
def test_consumer_resolves_hooks(
    package: Package,
    release: str,
    pkl_cache: Path,
    tmp_path: Path,
    expression: str,
    expected: str,
) -> None:
    """The packaged hooks module answers the way the templates promise."""
    consumer = hooks_consumer(package, tmp_path)
    result = pkl_eval(release, pkl_cache, tmp_path, str(consumer), "-x", expression)
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == expected


def test_consumer_rejects_an_unknown_group(
    package: Package, release: str, pkl_cache: Path, tmp_path: Path
) -> None:
    """A misspelled group fails with the group names, not with a quiet no-op."""
    consumer = hooks_consumer(package, tmp_path)
    result = pkl_eval(
        release, pkl_cache, tmp_path, str(consumer), "-x", 'Hooks.check(List("nope"))'
    )
    assert result.returncode != 0
    assert "is not a group" in result.stderr
