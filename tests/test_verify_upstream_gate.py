"""Focused gate coverage for scripts/verify_upstream.py.

Exit-code gate (finding 3) and per-node environment classification
(finding 4) run entirely on synthetic suite output and monkeypatched
clones — no real upstreams, no network.
"""

import importlib.util
import json
import re
from pathlib import Path

import pytest


def _load_verify_upstream():
    path = Path(__file__).resolve().parents[1] / "scripts" / "verify_upstream.py"
    spec = importlib.util.spec_from_file_location("verify_upstream", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture
def vu():
    return _load_verify_upstream()


def _res(stdout="", stderr="", returncode=1, duration_s=1.0):
    return {
        "argv": ["pytest"],
        "cwd": None,
        "returncode": returncode,
        "duration_s": duration_s,
        "stdout": stdout,
        "stderr": stderr,
    }


_MIXED_OUTPUT = """\
=================================== FAILURES ===================================
_______________________________ test_math ___________________________________

    def test_math():
>       assert 1 == 2
E       AssertionError

tests/test_logic.py:3: AssertionError
_______________________________ test_capture ________________________________

    def test_capture():
>       sd.OutputStream()
E       OSError: PortAudio error

tests/test_audio.py:7: OSError
========================= short test summary info ============================
FAILED tests/test_logic.py::test_math - AssertionError
FAILED tests/test_audio.py::test_capture - OSError: PortAudio error
2 failed in 0.42s
"""

_ALL_ENV_OUTPUT = """\
=================================== FAILURES ===================================
_______________________________ test_capture ________________________________

    def test_capture():
>       sd.OutputStream()
E       OSError: PortAudio error

tests/test_audio.py:7: OSError
========================= short test summary info ============================
FAILED tests/test_audio.py::test_capture - OSError: PortAudio error
1 failed in 0.42s
"""

_LOGIC_IN_ENV_NOISE_OUTPUT = """\
=================================== FAILURES ===================================
_______________________________ test_math ___________________________________

    def test_math():
>       assert 1 == 2
E       AssertionError

tests/test_logic.py:3: AssertionError
========================= short test summary info ============================
FAILED tests/test_logic.py::test_math - AssertionError
1 failed in 0.42s
"""

# the environment evidence lives only in the summary tail, far away from the
# failing node's own section: a logic failure must stay failed
_ENV_ONLY_IN_TAIL_OUTPUT = """\
=================================== FAILURES ===================================
_______________________________ test_math ___________________________________

    def test_math():
>       assert 1 == 2
E       AssertionError

tests/test_logic.py:3: AssertionError
========================= short test summary info ============================
FAILED tests/test_logic.py::test_math - AssertionError
ERROR tests/test_logic.py::test_math - OSError: audio device disappeared
1 failed, 1 error in 0.42s
"""


# ---- finding 4: environment_failed only when ALL failing nodes match ----


def test_all_env_nodes_classify_environment_failed(vu):
    suite = vu.summarize_suite(_res(stdout=_ALL_ENV_OUTPUT))
    assert suite["classification"] == "environment_failed"
    assert [n["node"] for n in suite["failing_nodes"]] == [
        "tests/test_audio.py::test_capture"
    ]


def test_mixed_logic_and_env_nodes_stay_failed(vu):
    suite = vu.summarize_suite(_res(stdout=_MIXED_OUTPUT))
    assert suite["classification"] == "failed"


def test_logic_failure_with_env_noise_elsewhere_stays_failed(vu):
    # 'audio device' appears in the summary tail (a teardown ERROR), but the
    # extracted failing node is a pure AssertionError: whole-suite regex
    # matching would have misclassified this as environment_failed
    suite = vu.summarize_suite(_res(stdout=_ENV_ONLY_IN_TAIL_OUTPUT))
    assert suite["classification"] == "failed"


def test_nodeless_output_keeps_whole_output_fallback(vu):
    # Swift-style output has no FAILED nodes; timing evidence in the tail
    # keeps the historical environment classification working
    suite = vu.summarize_suite(
        _res(stderr="Test Suite 'All tests' failed\nerror: timed out waiting")
    )
    assert suite["classification"] == "environment_failed"
    suite = vu.summarize_suite(_res(stderr="Test Suite 'All tests' failed\nerror: assertion failed"))
    assert suite["classification"] == "failed"


# ---- finding 3: the release gate exit code ------------------------------


def _gate_report(*suite_classifications, clone_failed=False):
    upstreams = {}
    for i, classification in enumerate(suite_classifications):
        entry = {"clone": {"cloned": True, "commit": "abc"}}
        if clone_failed and i == 0:
            entry["clone"] = {"cloned": False, "error": "fetch failed"}
        else:
            entry["python_suite"] = {"classification": classification}
            entry["swift_suite"] = {"classification": "passed"}
        upstreams[f"u{i}"] = entry
    return {"upstreams": upstreams}


def test_gate_zero_when_all_passed_or_skipped(vu):
    assert vu.gate_exit_code(_gate_report("passed", "passed")) == 0
    assert vu.gate_exit_code(_gate_report("not_run")) == 0


def test_gate_one_for_logic_failure(vu):
    assert vu.gate_exit_code(_gate_report("passed", "failed")) == 1
    assert vu.gate_exit_code(_gate_report("environment_failed", "failed")) == 1


def test_gate_distinct_code_for_pure_environment_failure(vu):
    assert vu.gate_exit_code(_gate_report("environment_failed")) == 2
    assert (
        vu.gate_exit_code(_gate_report("passed", "environment_failed"))
        == vu.EXIT_ENVIRONMENT_FAILED
    )
    assert vu.EXIT_ENVIRONMENT_FAILED not in (0, 1)


def test_gate_clone_failure_counts_as_environment(vu):
    # a clone that could not be verified must not read as a green gate,
    # even when every other upstream passed
    assert vu.gate_exit_code(_gate_report("passed", clone_failed=True)) == 2


def _patched_main(vu, monkeypatch, tmp_path, py_classification, sw_classification):
    lock = tmp_path / "lock.json"
    lock.write_text(
        json.dumps({"upstreams": {"demo": {"repo": "r", "commit": "c"}}}),
        encoding="utf-8",
    )
    monkeypatch.setattr(
        vu,
        "clone_pinned",
        lambda name, spec, dest: {
            "name": name,
            "cloned": True,
            "commit": spec["commit"],
            "verified": True,
            "path": str(dest),
        },
    )
    monkeypatch.setattr(
        vu,
        "python_suite",
        lambda name, root, skip: {"suite": "python", "classification": py_classification},
    )
    monkeypatch.setattr(
        vu,
        "swift_suite",
        lambda name, root, skip: {"suite": "swift", "classification": sw_classification},
    )
    monkeypatch.setattr(vu, "probe_shebangs", lambda root: [])
    monkeypatch.setattr(vu, "probe_spaced_vendor", lambda: {})
    return vu.main(["--lock", str(lock), "--workdir", str(tmp_path / "wd")])


def test_main_returns_zero_on_passed_gate(vu, monkeypatch, tmp_path):
    assert _patched_main(vu, monkeypatch, tmp_path, "passed", "passed") == 0


def test_main_returns_one_on_logic_failure(vu, monkeypatch, tmp_path):
    assert _patched_main(vu, monkeypatch, tmp_path, "failed", "passed") == 1


def test_main_returns_distinct_code_on_environment_failure(vu, monkeypatch, tmp_path):
    assert _patched_main(vu, monkeypatch, tmp_path, "environment_failed", "passed") == 2


def test_vendor_probe_docstring_matches_observed_wrappers(vu):
    # regression guard for the docstring fix: it must describe the observed
    # working uv /bin/sh wrappers, not claim they break
    doc = vu.probe_spaced_vendor.__doc__
    assert "/bin/sh" in doc
    assert "observed" in doc.lower()
    assert not re.search(r"must fail|are broken|do not exec", doc, re.I)
