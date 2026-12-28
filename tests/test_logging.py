import json
import logging
import os
import subprocess
import sys

import pytest
from log_helpers import backend_log_position, read_backend_logs

from dataagent import LaunchOptions, SemanticServiceClient, prepare_runtime
from dataagent.diagnostics.logging import configure_logging, log_context, register_log_secrets
from dataagent.diagnostics.render import log_event, redact_log_text, safe_error


@pytest.mark.parametrize(
    "level,visible", [("DEBUG", {"DEBUG", "INFO", "WARNING"}), ("WARNING", {"WARNING"})]
)
def test_console_level_does_not_change_file_level(tmp_path, level, visible):
    code = (
        "import logging; from dataagent.diagnostics.logging import configure_logging; "
        "configure_logging(); logger=logging.getLogger('test'); "
        "logger.debug('debug'); logger.info('info'); logger.warning('warning')"
    )
    result = subprocess.run(
        [sys.executable, "-c", code],
        env={
            **os.environ,
            "DATAAGENT_HOME": str(tmp_path),
            "DATAAGENT_LOG_CAPTURE": "",
            "DATAAGENT_CONSOLE_LOG_LEVEL": level,
        },
        capture_output=True,
        text=True,
        check=True,
    )
    assert {line.split()[1] for line in result.stderr.splitlines()} == visible
    records = read_backend_logs(tmp_path / "runtime/logs/backend").splitlines()
    assert {line.split()[1] for line in records} == {"INFO", "WARNING"}


def test_invalid_console_level_fails(tmp_path):
    result = subprocess.run(
        [sys.executable, "-m", "dataagent", "serve"],
        env={
            **os.environ,
            "DATAAGENT_HOME": str(tmp_path),
            "DATAAGENT_CONSOLE_LOG_LEVEL": "verbose",
        },
        capture_output=True,
        text=True,
    )
    assert result.returncode != 0
    assert "DATAAGENT_CONSOLE_LOG_LEVEL must be" in result.stderr


@pytest.fixture
def backend_log_dir(runtime, monkeypatch):
    monkeypatch.setattr("dataagent.diagnostics.logging._secrets", set())
    root = logging.getLogger()
    original = root.handlers[:]
    level = root.level
    configure_logging(runtime)
    yield runtime.paths.state_dir / "logs/backend"
    for handler in root.handlers[:]:
        root.removeHandler(handler)
        handler.close()
    root.handlers = original
    root.setLevel(level)


def read_latest_backend_log(directory):
    latest = max(directory.glob("backend_*.log"), key=lambda path: path.stem)
    return latest.read_text()


def test_full_diagnostics_and_hot_reload_secrets(backend_log_dir):
    logger = logging.getLogger("plugin.example")
    register_log_secrets(("old-key",))
    register_log_secrets(("new-key",))
    token = log_context.set({"threadId": "thread-test", "runId": "run-test"})
    try:
        try:
            raise ValueError("old-key new-key " + "x" * 4000 + "\nROOT_CAUSE_END")
        except ValueError as error:
            logger.exception("plugin failed")
            assert len(safe_error(error)["message"]) <= 1500
    finally:
        log_context.reset(token)
    text = read_latest_backend_log(backend_log_dir)
    assert " ERROR plugin.example threadId=thread-test runId=run-test | plugin failed" in text
    assert "test_full_diagnostics_and_hot_reload_secrets" in text
    assert "\n\tROOT_CAUSE_END" in text
    assert "old-key" not in text and "new-key" not in text


def test_signed_urls_and_otlp_auth_are_redacted(backend_log_dir):
    logging.getLogger("plugin").error(
        "GET https://user:pass@example.invalid/log?X-Amz-Signature=private-signature "
        "Authorization: Bearer private-bearer"
    )
    text = read_latest_backend_log(backend_log_dir)
    assert "private-signature" not in text and "private-bearer" not in text
    assert "user:pass" not in text


def test_independent_backend_startup_failure_is_persisted(tmp_path):
    home = tmp_path / "standalone"
    config = tmp_path / "bad.yaml"
    config.write_text("{invalid json")
    result = subprocess.run(
        [sys.executable, "-m", "dataagent", "serve", "--config", str(config)],
        env={**os.environ, "DATAAGENT_HOME": str(home)},
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert result.returncode == 1
    text = read_backend_logs(home / "runtime/logs/backend")
    assert "stage=prepare" in text and "\n\tTraceback" in text
    assert not list(home.rglob("deploy-*.log"))


def test_rotated_backend_files_remain_private(backend_log_dir):
    from dataagent.diagnostics.logging import PrivateRotatingFileHandler

    handler = next(
        h for h in logging.getLogger().handlers if isinstance(h, PrivateRotatingFileHandler)
    )
    handler.maximum = 200
    handler.total = 600
    for _ in range(8):
        logging.getLogger("plugin").warning("x" * 300)
    files = list(backend_log_dir.glob("backend_*.log"))
    assert len(files) == 3
    assert sum(f.stat().st_size for f in files) <= 600
    assert all(f.stat().st_size <= 200 for f in files)
    if os.name != "nt":
        assert all(file.stat().st_mode & 0o777 == 0o600 for file in files)


def test_large_diagnostic_redaction_is_bounded():
    result = subprocess.run(
        [
            sys.executable,
            "-c",
            "from dataagent.diagnostics.render import redact_log_text; "
            "value = redact_log_text('x' * 500000 + '\\nBearer large-log-secret'); "
            "assert len(value) >= 500000 and 'large-log-secret' not in value",
        ],
        capture_output=True,
        text=True,
        timeout=5,
    )
    assert result.returncode == 0, result.stderr


def test_quoted_credentials_with_spaces_are_fully_redacted(backend_log_dir):
    logging.getLogger("plugin").error(
        '{"password":"first middle last"} {"cookie": "session=first; id=last"}'
    )
    text = read_latest_backend_log(backend_log_dir)
    assert "first" not in text and "last" not in text


def test_runtime_registers_credentials_without_scrubbing_addresses_and_parameters(
    backend_log_dir, tmp_path, monkeypatch
):
    monkeypatch.setenv("KEYBOARD_LAYOUT", "en")
    monkeypatch.setenv("TOKENIZERS_PARALLELISM", "false")
    home = tmp_path / "home"
    config = home / "config.yaml"
    config.write_text(
        json.dumps(
            {
                "models": {
                    "primary": {
                        "name": "fixture",
                        "base_url": "http://model.invalid/v1",
                        "api_key": "model-private-key",
                    }
                },
                "semantic": {
                    "base_url": "http://10.0.0.8:8080",
                    "username": "svc",
                    "password": "semantic-private-password",
                },
                "plugins": {"enabled": []},
            }
        )
    )
    (home / ".mcp.yaml").write_text(
        json.dumps(
            {
                "mcpServers": {
                    "review": {
                        "command": "node",
                        "args": [
                            "npx",
                            "--token",
                            "cli-private-token",
                            "--password=cli-private-password",
                        ],
                        "env": {"SCENARIO": "svc", "LANG": "en", "API_KEY": "mcp-private-key"},
                    }
                }
            }
        )
    )
    prepared = prepare_runtime(LaunchOptions(cwd=tmp_path, config=config))
    ordinary = ("svc", "http://10.0.0.8:8080", "npx", "en")
    assert all(value not in prepared.redaction_secrets for value in ordinary)
    credentials = (
        "model-private-key",
        "semantic-private-password",
        "mcp-private-key",
        "cli-private-token",
        "cli-private-password",
    )
    assert all(value in prepared.redaction_secrets for value in credentials)
    configure_logging(prepared)
    try:
        raise ConnectionError(
            "target=http://10.0.0.8:8080 path=/opt/svc/npx/client.py open false "
            + " ".join(credentials)
        )
    except ConnectionError:
        logging.getLogger("svc.worker").exception("connection failed")
    text = read_latest_backend_log(backend_log_dir)
    assert " ERROR svc.worker " in text
    assert "target=http://10.0.0.8:8080 path=/opt/svc/npx/client.py open false" in text
    assert all(value not in text for value in credentials)


def test_short_credentials_redact_complete_values_without_corrupting_words_or_paths():
    assert redact_log_text("open /opt/en/client.py supplied en password=en", ("en",)) == (
        "open /opt/en/client.py supplied [REDACTED] password=[REDACTED]"
    )
    assert redact_log_text("https://host/rpc?token_count=128&key=abc") == (
        "https://host/rpc?token_count=128&key=[REDACTED]"
    )
    assert redact_log_text("https://user-only-token@host/path") == "https://[REDACTED]@host/path"
    assert redact_log_text("denied \x1b[31men\x1b[0m", ("en",)) == "denied [REDACTED]"
    assert redact_log_text(r"open C:\opt\en\client.py en.config en/client.py", ("en",)) == (
        r"open C:\opt\en\client.py en.config en/client.py"
    )


@pytest.mark.parametrize("suffix", [".", ":", ": denied", "...", ";", "!"])
def test_short_credentials_before_punctuation_are_redacted_in_public_errors_and_logs(suffix):
    message = f"Incorrect API key provided: abc123{suffix}"
    expected = f"Incorrect API key provided: [REDACTED]{suffix}"
    assert safe_error(RuntimeError(message), ("abc123",))["message"] == expected
    assert redact_log_text(message, ("abc123",)) == expected
    assert (
        redact_log_text(f"provided:abc123{suffix}", ("abc123",)) == f"provided:[REDACTED]{suffix}"
    )


def test_history_sql_keeps_working_when_the_log_directory_cannot_be_created(tmp_path):
    home = tmp_path / "home"
    (home / "runtime").mkdir(parents=True)
    (home / "runtime/logs").write_text("not a directory")
    (home / "config.yaml").write_text(
        json.dumps(
            {
                "models": {
                    "primary": {
                        "name": "fixture",
                        "base_url": "http://model.invalid/v1",
                        "api_key": "fixture-api-key",
                    }
                },
                "plugins": {"enabled": []},
            }
        )
    )
    result = subprocess.run(
        [sys.executable, "-m", "dataagent", "history-sql", "--if-enabled"],
        env={**os.environ, "DATAAGENT_HOME": str(home), "DATAAGENT_LOG_CAPTURE": ""},
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert result.returncode == 0, result.stderr
    assert json.loads(result.stdout)["status"] == "disabled"
    assert "stage=logging " in result.stderr


def test_borrowed_semantic_credentials_do_not_register_the_username():
    with SemanticServiceClient("http://10.0.0.8:8080", auth=("svc", "private-password")) as client:
        assert "svc" not in client.redaction_secrets
        assert "private-password" in client.redaction_secrets


def test_a2a_events_use_the_shared_text_writer_and_preserve_structured_fields(backend_log_dir):
    log_event(
        logging.getLogger("dataagent.a2a"),
        "a2a.assembly.failed",
        secrets=(),
        request_id="request-review",
        root_run_id="run-review",
        duration_ms=12,
        frames=[{"file": "/opt/svc/client.py", "line": 7}],
        message="failed test-secret",
    )
    record = read_latest_backend_log(backend_log_dir).splitlines()[-1]
    assert "event=a2a.assembly.failed " in record
    assert "request_id=request-review " in record
    assert "root_run_id=run-review " in record
    assert "duration_ms=12 " in record
    assert 'frames=[{"file":"/opt/svc/client.py","line":7}]' in record
    assert record.endswith(" | failed [REDACTED]")


def test_python_output_matches_node_capture(tmp_path):
    from pathlib import Path
    from shutil import which

    from dataagent.diagnostics.logging import JsonFormatter, TextFormatter

    node = which("node")
    if node is None:
        pytest.skip("Node is required to compare the two runtime formatters")
    record = logging.LogRecord(
        "plugin.sql", logging.ERROR, __file__, 1, "查询失败\n详细信息", (), None
    )
    record.threadId = "thread 1"
    record.runId = "r1"
    record.stack = "Traceback\n位置"
    direct = TextFormatter().format(record) + "\n"
    result = subprocess.run(
        [
            node,
            "--input-type=module",
            "-e",
            """
import { createLogger, captureOutput } from "./ui/shared/logging.mjs";
const output = captureOutput(createLogger(), { echo: process.stdout });
process.stdin.setEncoding("utf8");
for await (const chunk of process.stdin) output.append(chunk);
output.flush();
""",
        ],
        cwd=Path(__file__).resolve().parents[1],
        input=JsonFormatter().format(record) + "\n",
        text=True,
        capture_output=True,
        env={
            **os.environ,
            "DATAAGENT_HOME": str(tmp_path),
            "DATAAGENT_LOG_CAPTURE": "",
            "DATAAGENT_CONSOLE_LOG_LEVEL": "INFO",
        },
        check=True,
    )
    assert ' ERROR plugin.sql threadId="thread 1" runId=r1 | 查询失败' in direct
    assert direct.endswith("\n\t详细信息\n\tTraceback\n\t位置\n")
    assert result.stdout == direct == read_backend_logs(tmp_path / "runtime/logs/backend")


def test_backend_log_position_reads_only_this_round_across_rotations(tmp_path):
    assert backend_log_position(tmp_path) is None
    base = tmp_path / "backend_20261224120000.log"
    first = tmp_path / "backend_20261224120000-000001.log"
    second = tmp_path / "backend_20261224120000-000002.log"
    base.write_text("old\n")
    first.write_text("上一轮\n")
    before = backend_log_position(tmp_path)
    with first.open("a") as stream:
        stream.write("hook.before_agent\n")
    (tmp_path / "backend_20261224120001.log").write_text("hook.after_agent\n")
    second.write_text("hook.before_tool\nhook.after_tool\n")
    expected = "hook.before_agent\nhook.before_tool\nhook.after_tool\nhook.after_agent\n"
    assert read_backend_logs(tmp_path, since=before) == expected
    assert read_backend_logs(tmp_path) == "old\n上一轮\n" + expected
    base.unlink()
    first.unlink()
    assert read_backend_logs(tmp_path, since=before) == expected.removeprefix("hook.before_agent\n")


def test_python_and_node_rotate_in_one_directory(tmp_path):
    from pathlib import Path
    from shutil import which

    node = which("node")
    if not node:
        pytest.skip("Node required for mixed writer test")
    env = {
        **os.environ,
        "DATAAGENT_HOME": str(tmp_path),
        "DATAAGENT_LOG_CAPTURE": "",
    }
    worker = """
from dataagent.diagnostics.logging import PrivateRotatingFileHandler, configure_logging
import logging
configure_logging()
handler = next(h for h in logging.getLogger().handlers if isinstance(h, PrivateRotatingFileHandler))
handler.maximum, handler.total = 400, 20000
for i in range(100):
    logging.getLogger("worker").info("python-%d", i)
"""
    js = """
import {createLogger} from './ui/shared/logging.mjs';
const logger = createLogger({maxBytes: 400, totalMaxBytes: 20000});
for (let i = 0; i < 100; i++) logger.info('node-' + i);
"""
    root = Path(__file__).resolve().parents[1]
    with subprocess.Popen(
        [sys.executable, "-c", worker], env=env, cwd=root, stderr=subprocess.PIPE
    ) as py:
        subprocess.run([node, "--input-type=module", "-e", js], env=env, cwd=root, check=True)
        _, errors = py.communicate(timeout=20)
        assert py.returncode == 0, errors
    files = list((tmp_path / "runtime/logs/backend").glob("backend_*.log"))
    assert len(files) > 1 and all(p.stat().st_size <= 400 for p in files)
    messages = [line.split(" | ")[1] for p in files for line in p.read_text().splitlines()]
    assert sorted(messages) == sorted(
        f"{host}-{i}" for host in ("python", "node") for i in range(100)
    )


def test_cached_append_and_rotation_skip_history(tmp_path, monkeypatch):
    from pathlib import Path

    from dataagent.diagnostics import log_files

    for i in range(1000):
        (tmp_path / f"backend_20261221165832-{i:06d}.log").write_bytes(b"x" * 1000)
    log_files.append(tmp_path, b"first\n", 1000, 20_000_000)
    active = max(tmp_path.glob("backend_*.log"), key=lambda path: path.stem)
    iterdir, stat = Path.iterdir, Path.stat
    checked = []

    def scan(path):
        assert path != tmp_path
        return iterdir(path)

    def check(path, *args, **kwargs):
        if path.suffix == ".log":
            checked.append(path)
        return stat(path, *args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(Path, "iterdir", scan)
        patch.setattr(Path, "stat", check)
        log_files.append(tmp_path, b"next\n", 1000, 20_000_000)
        assert checked == [active]
        log_files.append(tmp_path, b"x" * 1000, 1000, 20_000_000)
    latest = max(tmp_path.glob("backend_*.log"), key=log_files._file_stamp)
    assert latest.read_bytes() == b"x" * 1000
    assert set(checked) <= {active, latest}
    assert active.read_bytes() == b"first\nnext\n"
    assert (tmp_path / ".writers/backend.active").read_text().split()[1] == "1000011"


def test_batch_pruning_only_on_overflow_includes_pending_line(tmp_path):
    from dataagent.diagnostics import log_files

    def write(index):
        log_files.append(tmp_path, f"{index:09d}\n".encode(), 10, 400)

    for i in range(40):
        write(i)
    assert len(list(tmp_path.glob("*.log"))) == 40
    write(40)
    # 410 bytes projected, remove three full files to reach exactly 95%.
    assert read_backend_logs(tmp_path) == "".join(f"{i:09d}\n" for i in range(3, 41))
    assert (tmp_path / ".writers/backend.active").read_text().split()[1] == "370"
    write(41)
    write(42)
    assert read_backend_logs(tmp_path) == "".join(f"{i:09d}\n" for i in range(3, 43))


def test_sequence_expands_across_writers_and_cache_rebuild(tmp_path):
    from shutil import which

    from dataagent.diagnostics import log_files

    node = which("node")
    if not node:
        pytest.skip("Node required for mixed writer test")
    # A future timestamp also exercises rotation after a clock rollback.
    prefix = "backend_20991231235959-"
    (tmp_path / f"{prefix}999998.log").write_bytes(b"a\n")
    log_files.append(tmp_path, b"b\n", 2, 20)
    script = """
import {appendLog} from './ui/shared/log-files.mjs';
appendLog(process.argv[1], 'backend', 'c\\n', {maximum: 2, total: 20});
"""
    subprocess.run([node, "--input-type=module", "-e", script, str(tmp_path)], check=True)
    log_files.append(tmp_path, b"d\n", 2, 20)
    (tmp_path / ".writers/backend.active").unlink()
    log_files.append(tmp_path, b"e\n", 2, 20)
    assert (tmp_path / f"{prefix}1000002.log").read_bytes() == b"e\n"
    assert read_backend_logs(tmp_path) == "a\nb\nc\nd\ne\n"


def test_interrupted_cached_rotation_forces_rescan(tmp_path, monkeypatch):
    from dataagent.diagnostics import log_files

    log_files.append(tmp_path, b"old\n", 4, 12)
    original = os.open

    def interrupt(path, flags, *args, **kwargs):
        if str(path).endswith(".log"):
            raise OSError("interrupted rotation")
        return original(path, flags, *args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(os, "open", interrupt)
        with pytest.raises(OSError, match="interrupted rotation"):
            log_files.append(tmp_path, b"new\n", 4, 12)
    assert not (tmp_path / ".writers/backend.active").exists()
    log_files.append(tmp_path, b"new\n", 4, 12)
    assert read_backend_logs(tmp_path) == "old\nnew\n"


def test_cached_append_recovers_after_quota_change_and_external_removal(tmp_path):
    from dataagent.diagnostics import log_files

    log_files.append(tmp_path, b"123456789\n", 10, 20)
    log_files.append(tmp_path, b"a\n", 10, 20)
    log_files.append(tmp_path, b"b\n", 10, 13)
    (active,) = tmp_path.glob("backend_*.log")
    assert active.read_bytes() == b"a\nb\n"
    active.unlink()
    log_files.append(tmp_path, b"fresh\n", 10, 20)
    assert next(tmp_path.glob("backend_*.log")).read_bytes() == b"fresh\n"


def test_rotation_from_epoch_filename_to_local_date(tmp_path, monkeypatch):
    from datetime import datetime

    from dataagent.diagnostics import log_files

    class FixedTime(datetime):
        @classmethod
        def now(cls):
            return cls(2026, 12, 21, 16, 58, 32)

    monkeypatch.setattr(log_files, "datetime", FixedTime)
    legacy = tmp_path / "backend_1798761599999.log"
    legacy.write_bytes(b"a\n")
    log_files.append(tmp_path, b"b\n", 4, 6)
    first = tmp_path / "backend_20261221165832.log"
    assert first.read_bytes() == b"b\n"
    log_files.append(tmp_path, b"ccc\n", 4, 6)
    assert not legacy.exists()
    assert (tmp_path / "backend_20261221165832-000001.log").read_bytes() == b"ccc\n"


def test_log_size_units(monkeypatch):
    from dataagent.diagnostics.log_files import limits

    monkeypatch.delenv("DATAAGENT_BACKEND_LOG_MAX_SIZE", raising=False)
    monkeypatch.delenv("DATAAGENT_BACKEND_LOG_TOTAL_MAX_SIZE", raising=False)
    assert limits() == (5_242_880, 20_971_520)
    monkeypatch.setenv("DATAAGENT_BACKEND_LOG_TOTAL_MAX_SIZE", "1GB")
    for value, size in [
        ("1MB", 1_048_576),
        (" 1024 kb ", 1_048_576),
        ("1048576B", 1_048_576),
        ("1048577", 1_048_577),
    ]:
        monkeypatch.setenv("DATAAGENT_BACKEND_LOG_MAX_SIZE", value)
        assert limits() == (size, 1_073_741_824)
    for value in ("0MB", "-5", "5XB", "1.5MB", "9007199254740992B", "2GB"):
        monkeypatch.setenv("DATAAGENT_BACKEND_LOG_MAX_SIZE", value)
        with pytest.raises(ValueError, match="DATAAGENT_BACKEND_LOG_"):
            limits()
    monkeypatch.setenv("DATAAGENT_BACKEND_LOG_MAX_SIZE", "1048575")
    with pytest.raises(ValueError, match="MAX_SIZE.*minimum 1MB"):
        limits()
    monkeypatch.setenv("DATAAGENT_BACKEND_LOG_MAX_SIZE", "1MB")
    monkeypatch.setenv("DATAAGENT_BACKEND_LOG_TOTAL_MAX_SIZE", "5242879B")
    with pytest.raises(ValueError, match="TOTAL_MAX_SIZE.*minimum 5MB"):
        limits()
    monkeypatch.setenv("DATAAGENT_BACKEND_LOG_TOTAL_MAX_SIZE", "5MB")
    assert limits() == (1_048_576, 5_242_880)
    monkeypatch.setenv("DATAAGENT_BACKEND_LOG_MAX_SIZE", "5MB")
    assert limits() == (5_242_880, 5_242_880)


def test_writer_recovers_ticket_from_previous_process_with_same_pid(tmp_path, monkeypatch):
    from dataagent.diagnostics import log_files

    monkeypatch.setattr(log_files, "_own_generation", lambda pid: "f" * 15)
    writers = tmp_path / ".writers"
    writers.mkdir()
    stale = writers / f".writer-0-{os.getpid()}-{'0' * 12}8000{'1' * 16}"
    stale.touch()
    with log_files.writer_lock(tmp_path):
        assert not stale.exists()
    assert list(writers.iterdir()) == []


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="requires Linux procfs")
@pytest.mark.parametrize("writer", ["python", "node"])
def test_writer_recovers_unreaped_process_tickets(tmp_path, writer):
    from pathlib import Path
    from shutil import which

    from dataagent.diagnostics import log_files

    node = which("node")
    if writer == "node" and not node:
        pytest.skip("Node required for Node writer test")

    with subprocess.Popen([sys.executable, "-c", "pass"]) as child:
        # Keep the zombie visible to both writers until the context manager reaps it.
        os.waitid(os.P_PID, child.pid, os.WEXITED | os.WNOWAIT)
        os.kill(child.pid, 0)
        generation = log_files._generation(child.pid)
        assert generation is not None
        nonce = generation[:12] + "8" + generation[12:] + "0" * 16
        writers = tmp_path / ".writers"
        writers.mkdir()
        (writers / f".writer-1-{child.pid}-{nonce}").touch()
        (writers / f".writer-0-{child.pid}-{'0' * 12}4000{'0' * 16}").touch()

        if writer == "python":
            log_files.append(tmp_path, b"recovered\n", 400, 800)
        else:
            script = """
import { appendLog } from "./ui/shared/log-files.mjs";
appendLog(process.argv[1], "backend", "recovered\\n", { maximum: 400, total: 800 });
"""
            subprocess.run(
                [node, "--input-type=module", "-e", script, str(tmp_path)],
                cwd=Path(__file__).resolve().parents[1],
                check=True,
                timeout=10,
            )
        assert not list(writers.glob(".writer-*"))
        assert next(tmp_path.glob("backend_*.log")).read_bytes() == b"recovered\n"


@pytest.mark.parametrize("captured", [False, True])
def test_debug_file_threshold_with_warning_console(tmp_path, captured):
    result = subprocess.run(
        [
            sys.executable,
            "-c",
            "import logging; from dataagent.diagnostics.logging import configure_logging; configure_logging(); logging.debug('detail'); logging.warning('alert')",
        ],
        env={
            **os.environ,
            "DATAAGENT_HOME": str(tmp_path),
            "DATAAGENT_FILE_LOG_LEVEL": " debug ",
            "DATAAGENT_CONSOLE_LOG_LEVEL": "WARNING",
            "DATAAGENT_LOG_CAPTURE": "backend" if captured else "",
        },
        capture_output=True,
        text=True,
        check=True,
    )
    if captured:
        assert [json.loads(line)["level"] for line in result.stderr.splitlines()] == [
            "DEBUG",
            "WARNING",
        ]
    else:
        assert "detail" not in result.stderr and "alert" in result.stderr
        text = next((tmp_path / "runtime/logs/backend").glob("*.log")).read_text()
        assert "detail" in text and "alert" in text
