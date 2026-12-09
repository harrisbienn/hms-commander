"""Exercise the generated compute script and launcher with synthetic failures."""

import importlib
import sys
from types import ModuleType, SimpleNamespace

import pytest

from hms_commander import HmsJython
from hms_commander._process import native_environment, run_owned


@pytest.mark.parametrize("java_error", [False, True])
@pytest.mark.parametrize("batch", [False, True])
def test_generated_script_retains_original_traceback(
    tmp_path, monkeypatch, capsys, java_error, batch
):
    # Jython exposes Java exceptions separately from Python Exception.
    class JavaException(BaseException):
        def printStackTrace(self):
            print("Caused by: synthetic nested Java cause", file=sys.stderr)

    def compute(run_name):
        if run_name == "Example":
            if java_error:
                raise JavaException("synthetic Java wrapper")
            raise ValueError("synthetic input detail")

    def exit_hms(code):
        raise SystemExit(code)

    model = ModuleType("hms.model")
    model.JythonHms = SimpleNamespace(
        OpenProject=lambda *args: None,
        SaveAllProjectComponents=lambda: None,
        ComputeRun=compute,
        Exit=exit_hms,
    )
    java = ModuleType("java.lang")
    java.Exception = JavaException
    monkeypatch.setitem(sys.modules, "java.lang", java)
    monkeypatch.setitem(sys.modules, "hms.model", model)
    if batch:
        script = HmsJython.generate_batch_compute_script(tmp_path, ["Example", "Later"])
    else:
        script = HmsJython.generate_compute_script(tmp_path, "Example")
    with pytest.raises(SystemExit) as exit_info:
        exec(compile(script, "generated_compute.py", "exec"), {})
    assert exit_info.value.code == (0 if batch else 1)
    captured = capsys.readouterr()
    assert "Traceback (most recent call last)" in captured.err
    assert "in compute" in captured.err
    assert "HMS_COMMANDER_COMPUTE_FAILED" in captured.err.splitlines()
    if java_error:
        assert "synthetic Java wrapper" in captured.err
        assert "Caused by: synthetic nested Java cause" in captured.err
    else:
        assert "ValueError: synthetic input detail" in captured.err
    if batch:
        assert "Later: Success" in captured.out


@pytest.mark.parametrize("legacy", [False, True])
@pytest.mark.parametrize(
    ("stream", "line", "succeeded"),
    [
        ("stderr", "HMS_COMMANDER_COMPUTE_FAILED", False),
        ("stdout", 'WARNING 15303:  Aborted run "Example".', False),
        ("stdout", 'Project opened successfully: WARNING 15303: Aborted run "X"', True),
        ("stdout", "Computation completed for: HMS_COMMANDER_COMPUTE_FAILED", True),
    ],
)
def test_launcher_uses_abort_evidence(
    tmp_path, monkeypatch, caplog, legacy, stream, line, succeeded
):
    module = importlib.import_module("hms_commander.HmsJython")
    java = tmp_path / ("java" if legacy else "jre") / "bin" / "java.exe"
    java.parent.mkdir(parents=True)
    java.touch()
    (tmp_path / "hms.jar").touch()
    source = (
        f"import sys; print({line!r}, file=sys.{stream}); "
        "print('End script'); print('Exit code 0'); print('x' * 1024); "
        "print('SystemExit: 0', file=sys.stderr); print('x' * 1024, file=sys.stderr)"
    )
    outcome = run_owned(
        [sys.executable, "-I", "-c", source],
        cwd=tmp_path, output_dir=tmp_path, timeout=10, env=native_environment(),
        log_limit=16, tail_limit=32,
    )
    monkeypatch.setattr(module, "run_owned", lambda *args, **kwargs: outcome)
    launch = HmsJython._execute_via_java_3x if legacy else HmsJython._execute_via_java
    success, _, _ = launch(tmp_path / "script.py", tmp_path)
    assert success is succeeded
    if not succeeded:
        assert str(outcome.evidence_path) in caplog.text
