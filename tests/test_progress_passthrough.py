"""mist-progress passes a command's lines through. Under a pty each line ends
with \\r\\n, and until 2026-12-14 that \\r read as a redraw frame, so
`mist-progress run` printed an empty line for each line of ordinary output."""
import importlib.machinery
import importlib.util
import io
import os
import subprocess
import sys

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
CLI = os.path.join(REPO, "bin", "mist-progress")


def _load():
    loader = importlib.machinery.SourceFileLoader("mist_progress_cli", CLI)
    spec = importlib.util.spec_from_loader(loader.name, loader)
    mod = importlib.util.module_from_spec(spec)
    loader.exec_module(mod)
    return mod


def _through(chunks, raw=False):
    out = io.BytesIO()
    p = _load().Passthrough(out, raw=raw)
    for c in chunks:
        p.write(c)
    p.close()
    return out.getvalue()


def test_a_plain_line_passes_with_or_without_a_pty():
    assert _through([b"hello\n", b"world\n"]) == b"hello\nworld\n"
    assert _through([b"hello\r\n", b"world\r\n"]) == b"hello\nworld\n"             # a pty's line end
    assert _through([b"hel", b"lo\r", b"\nwor", b"ld\r\n"]) == b"hello\nworld\n"   # split across reads
    assert _through([b"\r\n", b"a\r\n"]) == b"\na\n"                               # an empty line stays one


def test_a_meter_collapses_to_its_last_frame():
    assert _through([b" 10%\r 50%\r100%\n"]) == b"100%\n"
    assert _through([b" 10%\r 50%\r100%\r\n"]) == b"100%\n"
    assert _through([b"working\r       \rdone\r\n"]) == b"done\n"
    assert _through([b" 10%\r 50%\r"]) == b" 50%\n"                 # no line end at exit: the last frame is kept
    assert _through([b"tail with no newline"]) == b"tail with no newline\n"


def test_raw_changes_nothing():
    assert _through([b"a\r\n", b"10%\r20%\r"], raw=True) == b"a\r\n10%\r20%\r"


def test_run_prints_the_output_of_the_command_under_a_pty():
    # No session in the environment: the CLI posts no bar and still runs the command.
    env = {k: v for k, v in os.environ.items() if k not in ("MIST_CONSOLE_SESSION", "MIST_CONSOLE_URL")}
    code = "print('line one'); print('line two')"
    for extra in ([], ["--no-pty"]):
        r = subprocess.run([sys.executable, CLI, "run", "--label", "t", *extra, "--", sys.executable, "-c", code],
                           capture_output=True, text=True, env=env, timeout=30, check=False)
        assert (r.returncode, r.stdout) == (0, "line one\nline two\n"), extra
