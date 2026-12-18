"""Public-core packaging: strict allowlist, quarantine and secret scan.

``package_core`` may only ever copy source, tests, docs, scripts, the
signed workflow pack, dependency metadata, README, MIT LICENSE and NOTICE
from the source tree. Runtime directories, observations, run logs,
databases, real projects, credentials, paid packs and signing keys never
enter the public core — and neither does the output directory itself when
a caller points it inside the source tree. Files whose contents match
sensitive patterns are quarantined, including any file that happens to
contain the current ``WORKBENCH_ACTION_SIGNING_KEY`` value.
"""

from pathlib import Path

import pytest

from workbench_action.hermass import (
    SIGNING_KEY_ENV,
    PackError,
    package_core,
)

REPO_ROOT = Path(__file__).resolve().parents[1]


def _make_source_tree(root: Path) -> Path:
    (root / "src" / "pkg").mkdir(parents=True)
    (root / "src" / "pkg" / "__init__.py").write_text('"""pkg"""\n', "utf-8")
    (root / "src" / "pkg" / "core.py").write_text("VALUE = 1\n", "utf-8")
    (root / "tests").mkdir()
    (root / "tests" / "test_core.py").write_text(
        "def test_value():\n    assert True\n", "utf-8")
    (root / "docs").mkdir()
    (root / "docs" / "guide.md").write_text("# guide\n", "utf-8")
    (root / "scripts").mkdir()
    (root / "scripts" / "tool.py").write_text("print('ok')\n", "utf-8")
    (root / "workflows" / "hermass" / "v1").mkdir(parents=True)
    (root / "workflows" / "hermass" / "v1" / "manifest.json").write_text(
        "{}\n", "utf-8")
    for name, text in {
        "pyproject.toml": "[project]\nname = 'x'\n",
        "uv.lock": "version = 1\n",
        "README.md": "# x\n",
        "LICENSE": "MIT\n",
        "NOTICE": "attribution\n",
        "AGENTS.md": "rules\n",
        "vendor.lock.json": "{}\n",
    }.items():
        (root / name).write_text(text, "utf-8")
    return root


def _write(root: Path, rel: str, text: str) -> Path:
    path = root / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, "utf-8")
    return path


def test_distribution_excludes_secrets_and_runtime_files(tmp_path):
    result = package_core(tmp_path)
    assert not result.contains([".work", "observations", "run_logs",
                                "credentials"])
    assert not result.contains_secret_patterns()


def test_package_includes_allowlisted_product_files(tmp_path):
    result = package_core(tmp_path / "core")
    for rel in (
        Path("src/workbench_action/hermass/pack.py"),
        Path("src/workbench_action/hermass/client.py"),
        Path("tests/test_pack.py"),
        Path("tests/fakes/hermass_api.py"),
        Path("scripts/verify_fixture.py"),
        Path("workflows/hermass/v1/manifest.json"),
        Path("pyproject.toml"),
        Path("uv.lock"),
        Path("README.md"),
        Path("LICENSE"),
        Path("NOTICE"),
    ):
        assert rel in result.files, rel
    # Acceptance evidence never enters the public core.
    assert Path("docs/evidence/m0-baseline.json") not in result.files
    assert not result.contains_secret_patterns()


def test_package_quarantines_planted_secret_file(tmp_path):
    source = _make_source_tree(tmp_path / "src_tree")
    planted = _write(source, "src/app/aws_" + "credentials.txt",
                     "aws_access_key_id = AKIA" + "IOSFODNN7EXAMPLE\n")
    _write(source, "src/app/normal.py", "VALUE = 2\n")
    result = package_core(tmp_path / "out", src_root=source)
    assert planted.relative_to(source) in result.quarantined
    assert planted.relative_to(source) not in result.files
    assert Path("src/app/normal.py") in result.files
    assert not result.contains_secret_patterns()


def test_package_quarantines_private_key_material(tmp_path):
    source = _make_source_tree(tmp_path / "src_tree")
    planted = _write(source, "src/tls/server.pem",
                     "-----BEGIN " + "PRIVATE KEY-----\nnot-a-real-key\n"
                     "-----END " + "PRIVATE KEY-----\n")
    result = package_core(tmp_path / "out", src_root=source)
    assert planted.relative_to(source) in result.quarantined
    assert planted.relative_to(source) not in result.files
    assert not result.contains_secret_patterns()


def test_package_never_leaks_env_signing_key(tmp_path, monkeypatch):
    source = _make_source_tree(tmp_path / "src_tree")
    marker = "wba-test-" + "signing-key-value-123"
    monkeypatch.setenv(SIGNING_KEY_ENV, marker)
    planted = _write(source, "src/backup/key_note.txt",
                     f"backup of signing key: {marker}\n")
    result = package_core(tmp_path / "out", src_root=source)
    assert planted.relative_to(source) in result.quarantined
    assert planted.relative_to(source) not in result.files
    assert not result.contains_secret_patterns()


def test_package_skips_runtime_directories_and_caches(tmp_path):
    source = _make_source_tree(tmp_path / "src_tree")
    _write(source, ".work/notes.txt", "scratch\n")
    _write(source, "observations/frame.json", "{}\n")
    _write(source, "run_logs/run.log", "log\n")
    _write(source, "src/pkg/__pycache__/core.cpython-313.pyc", "junk")
    _write(source, "src/pkg/core.py.log", "log\n")
    result = package_core(tmp_path / "out", src_root=source)
    assert not result.contains([".work", "observations", "run_logs",
                                "__pycache__"])
    assert not any(str(rel).endswith(".pyc") for rel in result.files)
    assert not any(str(rel).endswith(".log") for rel in result.files)


def test_out_dir_inside_source_tree_is_never_packaged(tmp_path):
    source = _make_source_tree(tmp_path / "src_tree")
    out_dir = source / "dist" / "core"
    result = package_core(out_dir, src_root=source)
    assert all("dist" not in rel.parts for rel in result.files)
    assert not result.contains(["dist"])
    with pytest.raises(PackError) as err:
        package_core(out_dir, src_root=source)
    assert "out_dir_not_empty" in str(err.value)


def test_package_refuses_nonempty_out_dir(tmp_path):
    source = _make_source_tree(tmp_path / "src_tree")
    out_dir = tmp_path / "out"
    out_dir.mkdir()
    (out_dir / "stale.txt").write_text("stale\n", "utf-8")
    with pytest.raises(PackError) as err:
        package_core(out_dir, src_root=source)
    assert "out_dir_not_empty" in str(err.value)


def test_package_fails_when_required_entries_missing(tmp_path):
    source = tmp_path / "src_tree"
    (source / "src").mkdir(parents=True)
    (source / "tests").mkdir()
    with pytest.raises(PackError) as err:
        package_core(tmp_path / "out", src_root=source)
    assert "missing_required_entry" in str(err.value)


def test_package_fails_when_source_root_missing(tmp_path):
    with pytest.raises(PackError) as err:
        package_core(tmp_path / "out", src_root=tmp_path / "nope")
    assert "source_root_missing" in str(err.value)


def test_package_quarantines_symlink_pointing_outside_source_tree(tmp_path):
    source = _make_source_tree(tmp_path / "src_tree")
    outside = tmp_path / "outside"
    outside.mkdir()
    secret = outside / "session.txt"
    secret.write_text("plain out-of-tree session data\n", "utf-8")
    link = source / "src" / "linked.json"
    link.symlink_to(secret)
    result = package_core(tmp_path / "out", src_root=source)
    assert Path("src/linked.json") in result.quarantined
    assert Path("src/linked.json") not in result.files
    assert not (tmp_path / "out" / "src" / "linked.json").exists()
    packaged = "".join(
        path.read_text("utf-8", errors="ignore")
        for path in (tmp_path / "out").rglob("*") if path.is_file())
    assert "out-of-tree session data" not in packaged


def test_package_quarantines_symlink_even_inside_source_tree(tmp_path):
    source = _make_source_tree(tmp_path / "src_tree")
    link = source / "src" / "alias.md"
    link.symlink_to(source / "docs" / "guide.md")
    result = package_core(tmp_path / "out", src_root=source)
    assert Path("src/alias.md") in result.quarantined
    assert Path("src/alias.md") not in result.files
    assert not (tmp_path / "out" / "src" / "alias.md").exists()


def test_package_excludes_acceptance_evidence_tree(tmp_path):
    source = _make_source_tree(tmp_path / "src")
    _write(source, "docs/evidence/H01/run-x.json", "{}\n")
    _write(source, "docs/evidence/hermass-m1-baseline.json", "{}\n")
    _write(source, "docs/guide.md", "# guide\n")
    result = package_core(tmp_path / "out", src_root=source)
    assert Path("docs/evidence/H01/run-x.json") not in result.files
    assert Path("docs/evidence/hermass-m1-baseline.json") not in result.files
    assert Path("docs/guide.md") in result.files


def test_package_quarantines_synthetic_home_path_content(tmp_path):
    # Synthetic local-path content only — never a real secret or real path.
    # Built at runtime so this test file itself stays package-clean.
    synthetic_home = "/".join(["", "Users", "syntheticuser", "ws", "out.json"])
    source = _make_source_tree(tmp_path / "src")
    _write(source, "docs/notes.md",
           f"captured on {synthetic_home} by the runner\n")
    result = package_core(tmp_path / "out", src_root=source)
    assert Path("docs/notes.md") not in result.files
    assert Path("docs/notes.md") in result.quarantined
    assert not (tmp_path / "out" / "docs" / "notes.md").exists()
