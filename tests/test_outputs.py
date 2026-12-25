"""Outputs come from session files, not custom AG-UI artifact events."""

import asyncio
import os
import shutil
import sys
from dataclasses import replace
from urllib.parse import quote

import httpx
import pytest
from conftest import ScriptedModel, call
from langchain_core.messages import AIMessage
from test_api import client_for, query, sse, terminal

from dataagent.server import outputs
from dataagent.server.outputs import PREVIEW_BYTES, list_outputs


@pytest.mark.parametrize("custom", [False, True])
async def test_native_output_listing_and_preview_survive_restart(runtime, tmp_path, custom):
    if custom:
        runtime = replace(runtime, paths=replace(runtime.paths, output_root=tmp_path / "reports"))
    model = ScriptedModel(
        responses=[
            call(
                "write_file",
                {
                    "file_path": str(runtime.paths.for_session("thread-1").outputs / "销售报告.md"),
                    "content": "# Sales\n\nTotal: 42",
                },
            ),
            AIMessage(content="Saved"),
        ]
    )
    async with client_for(runtime, model) as (client, _):
        assert (await client.get("/api/v1/sessions/new/outputs")).status_code == 404
        events = sse(await client.post("/api/v1/runs", json=query()))
        assert terminal(events) == ["RUN_FINISHED"]
        assert not any(event.get("name") == "artifact" for event in events)
        response = await client.get("/api/v1/sessions/thread-1/outputs")
        assert response.status_code == 200
        assert [file["path"] for file in response.json()["data"]["files"]] == ["销售报告.md"]
        assert response.json()["data"]["files"][0]["size"] > 0

    restarted = replace(runtime, paths=replace(runtime.paths, output_root=tmp_path / "new-reports"))
    async with client_for(restarted, ScriptedModel(responses=[])) as (client, app):
        assert (await client.get("/api/v1/sessions/thread-1/outputs")).json()[
            "data"
        ] == response.json()["data"]
        preview = await client.get(
            "/api/v1/sessions/thread-1/outputs/preview", params={"path": "销售报告.md"}
        )
        assert preview.json()["data"]["content"] == "# Sales\n\nTotal: 42"
        assert not app.state.agents.cache  # Listing/preview never assembles an Agent.


@pytest.mark.parametrize("internal_directories", [True, False])
async def test_outputs_only_list_current_session_regular_business_files(
    runtime, tmp_path, internal_directories
):
    async with client_for(runtime, ScriptedModel(responses=[])) as (client, app):
        for thread in ("one", "two"):
            runtime.paths.open_session(thread, create=True)
            await app.state.sessions.start(runtime.paths.user_id, thread, "run", "test")
        root = runtime.paths.for_session("one").outputs
        other = runtime.paths.for_session("two").outputs
        (other / "private.txt").write_text("other-session")
        (root / "nested").mkdir()
        (root / "nested" / "result.csv").write_text("name,total\na,42")
        for name in ("conversation_history", "large_tool_results"):
            path = root / "artifacts" / name
            if internal_directories:
                path.mkdir()
                (path / "internal.txt").write_text("internal")
            else:
                path.write_text("internal")
        (root / "artifacts" / "chart.svg").write_text("<svg/>")
        (root / "link.txt").symlink_to(other / "private.txt")
        (root / "linked-directory").symlink_to(other, target_is_directory=True)
        os.mkfifo(root / "pipe")
        files = (await client.get("/api/v1/sessions/one/outputs")).json()["data"]["files"]
        assert {file["path"] for file in files} == {"nested/result.csv", "artifacts/chart.svg"}
        for path in (
            "link.txt",
            "linked-directory/private.txt",
            "pipe",
            "missing.txt",
            "artifacts/conversation_history",
            "artifacts/large_tool_results",
            "artifacts/conversation_history/internal.txt",
        ):
            result = await client.get("/api/v1/sessions/one/outputs/preview", params={"path": path})
            assert result.status_code == 404
        for path in (
            "../private-state",
            str(other / "private.txt"),
            "nested/../../private-state",
            "..\\..\\private-state",
        ):
            result = await client.get("/api/v1/sessions/one/outputs/preview", params={"path": path})
            assert result.status_code == 400
        await app.state.sessions.start("someone-else", "foreign", "run", "test")
        assert (await client.get("/api/v1/sessions/foreign/outputs")).status_code == 404
        (root / "nested" / "result.csv").unlink()
        files = (await client.get("/api/v1/sessions/one/outputs")).json()["data"]["files"]
        assert [file["path"] for file in files] == ["artifacts/chart.svg"]


async def test_output_preview_limits_binary_and_changed_root(runtime, tmp_path):
    async with client_for(runtime, ScriptedModel(responses=[])) as (client, app):
        runtime.paths.open_session("one", create=True)
        await app.state.sessions.start(runtime.paths.user_id, "one", "run", "test")
        root = runtime.paths.for_session("one").outputs
        (root / "large.md").write_text("中" * PREVIEW_BYTES)
        (root / "binary.png").write_bytes(b"\x89PNG\x00\xff")
        (root / "empty.txt").touch()
        response = await client.get(
            "/api/v1/sessions/one/outputs/preview", params={"path": "large.md"}
        )
        assert response.status_code == 200
        body = response.json()["data"]
        assert body["path"] == "large.md" and body["truncated"] is True
        assert "Preview truncated" not in body["content"]
        assert len(response.content) < PREVIEW_BYTES + 1024
        assert (
            await client.get("/api/v1/sessions/one/outputs/preview", params={"path": "binary.png"})
        ).status_code == 415
        empty = (
            await client.get("/api/v1/sessions/one/outputs/preview", params={"path": "empty.txt"})
        ).json()["data"]
        assert empty == {"type": "file", "path": "empty.txt", "content": "", "truncated": False}
        root.rename(root.with_name("saved-outputs"))
        root.symlink_to(tmp_path, target_is_directory=True)
        assert (await client.get("/api/v1/sessions/one/outputs")).status_code == 409
        assert (
            await client.get("/api/v1/sessions/one/outputs/preview", params={"path": "something"})
        ).status_code == 404


def test_listing_errors_are_not_hidden_as_empty(tmp_path, monkeypatch):
    def failed_walk(root, *, onerror, followlinks):
        onerror(PermissionError("denied"))
        return []

    monkeypatch.setattr("dataagent.server.outputs.os.walk", failed_walk)
    with pytest.raises(PermissionError):
        list_outputs(tmp_path)


async def test_output_download_and_content_serve_files(runtime, tmp_path):
    async with client_for(runtime, ScriptedModel(responses=[])) as (client, app):
        runtime.paths.open_session("one", create=True)
        await app.state.sessions.start(runtime.paths.user_id, "one", "run", "test")
        root = runtime.paths.for_session("one").outputs
        payload = b"\x89PNG\x00\xff" + os.urandom(128)
        (root / "chart.png").write_bytes(payload)
        (root / "sql").mkdir()
        (root / "sql" / "create_t.sql").write_text("CREATE TABLE t (id INT);\n")
        (root / "季度报告 final.md").write_text("# 报告")
        download = await client.get(
            "/api/v1/sessions/one/outputs/download", params={"path": "chart.png"}
        )
        assert download.status_code == 200
        assert download.content == payload
        assert download.headers["content-type"] == "image/png"
        assert download.headers["content-disposition"].startswith("attachment; filename=")
        assert download.headers["x-content-type-options"] == "nosniff"
        assert "content-security-policy" not in download.headers
        sql = await client.get(
            "/api/v1/sessions/one/outputs/download", params={"path": "sql/create_t.sql"}
        )
        assert sql.status_code == 200
        assert sql.content == b"CREATE TABLE t (id INT);\n"
        inline = await client.get(
            "/api/v1/sessions/one/outputs/content", params={"path": "chart.png"}
        )
        assert inline.status_code == 200
        assert inline.headers["content-disposition"].startswith("inline; filename=")
        assert inline.headers["content-security-policy"] == "sandbox"
        assert inline.headers["x-content-type-options"] == "nosniff"
        utf8 = await client.get(
            "/api/v1/sessions/one/outputs/download", params={"path": "季度报告 final.md"}
        )
        assert utf8.status_code == 200
        assert "filename*=utf-8''" in utf8.headers["content-disposition"]
        assert quote("季度报告 final.md") in utf8.headers["content-disposition"]
        (root / "report.pdf").write_bytes(b"%PDF-1.4\n1 0 obj\nstream\n%%EOF\n")
        pdf_inline = await client.get(
            "/api/v1/sessions/one/outputs/content", params={"path": "report.pdf"}
        )
        assert pdf_inline.status_code == 200
        assert pdf_inline.headers["content-type"] == "application/pdf"
        assert pdf_inline.headers["content-disposition"].startswith("inline; filename=")
        # The browser's built-in PDF viewer renders the file; the sandbox header
        # is exempted so it cannot blank the viewer.
        assert "content-security-policy" not in pdf_inline.headers
        assert pdf_inline.headers["x-content-type-options"] == "nosniff"


async def test_output_content_by_path_serves_and_guards(runtime, tmp_path):
    """Path-suffix content route serves iframe documents and keeps the guards.

    Relative subresources resolve against the document URL and land back on
    this route; traversal, symlinks, internal dirs and foreign sessions are
    refused exactly like the query-parameter twin.
    """
    async with client_for(runtime, ScriptedModel(responses=[])) as (client, app):
        for thread in ("one", "two"):
            runtime.paths.open_session(thread, create=True)
            await app.state.sessions.start(runtime.paths.user_id, thread, "run", "test")
        root = runtime.paths.for_session("one").outputs
        other = runtime.paths.for_session("two").outputs
        (root / "reports").mkdir()
        (root / "reports" / "report.html").write_text("<p>ok</p>")
        (root / "reports" / "chart.png").write_bytes(b"\x89PNG\x00\xff" + os.urandom(32))
        (root / "季度报告.md").write_text("# 报告")
        (other / "private.txt").write_text("other-session")
        (root / "artifacts" / "conversation_history").mkdir(parents=True)
        (root / "artifacts" / "conversation_history" / "internal.txt").write_text("internal")
        (root / "link.txt").symlink_to(other / "private.txt")

        base = "/api/v1/sessions/one/outputs/content"
        doc = await client.get(f"{base}/reports/report.html")
        assert doc.status_code == 200
        assert doc.text == "<p>ok</p>"
        assert doc.headers["content-type"].startswith("text/html")
        assert doc.headers["content-disposition"].startswith("inline; filename=")
        assert doc.headers["content-security-policy"] == "sandbox"
        assert doc.headers["x-content-type-options"] == "nosniff"
        assert doc.headers["cache-control"] == "no-cache"
        sub = await client.get(f"{base}/reports/chart.png")
        assert sub.status_code == 200
        assert sub.headers["cache-control"] == "no-cache"
        utf8 = await client.get(f"{base}/{quote('季度报告.md')}")
        assert utf8.status_code == 200
        assert utf8.text == "# 报告"

        # %2e%2e survives client-side dot-segment normalization; the decoded
        # ".." must still be refused by output_file.
        for suffix in (
            "%2e%2e/private-state",
            "nested/%2e%2e/%2e%2e/private-state",
            "..%5C..%5Cprivate-state",
            "%2Fetc%2Fpasswd",
            "link.txt",
            "missing.txt",
            "artifacts/conversation_history/internal.txt",
        ):
            result = await client.get(f"{base}/{suffix}")
            assert result.status_code in (400, 404), (suffix, result.status_code)
        empty = await client.get(base + "/")
        assert empty.status_code == 400
        await app.state.sessions.start("someone-else", "foreign", "run", "test")
        foreign = await client.get("/api/v1/sessions/foreign/outputs/content/private.txt")
        assert foreign.status_code == 404
        root.rename(root.with_name("saved-outputs"))
        root.symlink_to(tmp_path, target_is_directory=True)
        result = await client.get(f"{base}/whatever.txt")
        assert result.status_code == 404


@pytest.mark.parametrize("suffix", ["download", "content"])
async def test_output_serving_matches_preview_guards(runtime, tmp_path, suffix):
    async with client_for(runtime, ScriptedModel(responses=[])) as (client, app):
        for thread in ("one", "two"):
            runtime.paths.open_session(thread, create=True)
            await app.state.sessions.start(runtime.paths.user_id, thread, "run", "test")
        root = runtime.paths.for_session("one").outputs
        other = runtime.paths.for_session("two").outputs
        (other / "private.txt").write_text("other-session")
        (root / "artifacts" / "conversation_history").mkdir(parents=True)
        (root / "artifacts" / "conversation_history" / "internal.txt").write_text("internal")
        (root / "link.txt").symlink_to(other / "private.txt")
        base = f"/api/v1/sessions/one/outputs/{suffix}"
        for path in (
            "link.txt",
            "missing.txt",
            "artifacts/conversation_history",
            "artifacts/conversation_history/internal.txt",
        ):
            result = await client.get(base, params={"path": path})
            assert result.status_code == 404
        for path in (
            "../private-state",
            str(other / "private.txt"),
            "nested/../../private-state",
            "..\\..\\private-state",
        ):
            result = await client.get(base, params={"path": path})
            assert result.status_code == 400
        await app.state.sessions.start("someone-else", "foreign", "run", "test")
        foreign = await client.get(
            "/api/v1/sessions/foreign/outputs/" + suffix, params={"path": "private.txt"}
        )
        assert foreign.status_code == 404
        root.rename(root.with_name("saved-outputs"))
        root.symlink_to(tmp_path, target_is_directory=True)
        result = await client.get(base, params={"path": "whatever.txt"})
        assert result.status_code == 404


def _hooked_client(app, on_headers):
    """ASGI client whose `send` swaps the served file right after the headers go out."""

    async def hooked_app(scope, receive, send):
        async def hooked_send(message):
            if message["type"] == "http.response.start":
                on_headers()
            await send(message)

        await app(scope, receive, hooked_send)

    return httpx.AsyncClient(
        transport=httpx.ASGITransport(app=hooked_app),
        base_url="http://127.0.0.1:8787",
    )


async def _started_session(runtime, app):
    runtime.paths.open_session("one", create=True)
    await app.state.sessions.start(runtime.paths.user_id, "one", "run", "test")
    return runtime.paths.for_session("one").outputs


@pytest.mark.parametrize("suffix", ["download", "content"])
async def test_output_serving_serves_one_copy_when_file_is_replaced(runtime, suffix):
    async with client_for(runtime, ScriptedModel(responses=[])) as (_client, app):
        root = await _started_session(runtime, app)
        target = root / "replaced.bin"
        target.write_bytes(b"abc")
        replacements = []

        def replace_file():
            # Whole-file replacement under the same name after the headers are
            # out: a 3-byte file becomes an 8-byte file on a new inode.
            swap = root / "replaced.new"
            swap.write_bytes(b"12345678")
            os.replace(swap, target)
            replacements.append(True)

        async with _hooked_client(app, replace_file) as client:
            response = await client.get(
                f"/api/v1/sessions/one/outputs/{suffix}", params={"path": "replaced.bin"}
            )
        assert replacements == [True]
        # Content-length and body come from the same opened copy, byte for byte.
        assert response.headers["content-length"] == "3"
        assert response.content == b"abc"
        # The replacement itself is left untouched on disk.
        assert target.read_bytes() == b"12345678"


async def test_output_serving_range_slices_the_opened_copy(runtime):
    async with client_for(runtime, ScriptedModel(responses=[])) as (_client, app):
        root = await _started_session(runtime, app)
        target = root / "ranged.bin"
        target.write_bytes(b"abcdef")

        def replace_file():
            swap = root / "ranged.new"
            swap.write_bytes(b"123456789")
            os.replace(swap, target)

        async with _hooked_client(app, replace_file) as client:
            response = await client.get(
                "/api/v1/sessions/one/outputs/download",
                params={"path": "ranged.bin"},
                headers={"Range": "bytes=1-3"},
            )
        # 206 partial content sliced from the opened 6-byte copy, not the 9-byte replacement.
        assert response.status_code == 206
        assert response.headers["content-length"] == "3"
        assert response.headers["content-range"] == "bytes 1-3/6"
        assert response.content == b"bcd"


async def test_output_serving_multiple_ranges(runtime):
    async with client_for(runtime, ScriptedModel(responses=[])) as (_client, app):
        root = await _started_session(runtime, app)
        (root / "multi.bin").write_bytes(b"abcdef")
        async with _hooked_client(app, lambda: None) as client:
            response = await client.get(
                "/api/v1/sessions/one/outputs/download",
                params={"path": "multi.bin"},
                headers={"Range": "bytes=0-1,4-5"},
            )
        assert response.status_code == 206
        assert response.headers["content-type"].startswith("multipart/byteranges; boundary=")
        # The multipart body is exactly as long as its content-length promises.
        assert response.headers["content-length"] == str(len(response.content))
        assert b"Content-Range: bytes 0-1/6" in response.content
        assert b"Content-Range: bytes 4-5/6" in response.content
        assert b"ab" in response.content and b"ef" in response.content


def _swap_after_check(root, target, replacement, monkeypatch):
    """Race the check→open window: swap `target` once the pre-flight check passed."""

    real_output_file = outputs.output_file

    def swapped_output_file(check_root, relative):
        checked = real_output_file(check_root, relative)
        if target.is_dir() and not target.is_symlink():
            shutil.rmtree(target)
        else:
            target.unlink(missing_ok=True)
        target.symlink_to(replacement, target_is_directory=replacement.is_dir())
        return checked

    monkeypatch.setattr(outputs, "output_file", swapped_output_file)


@pytest.mark.skipif(
    os.open not in os.supports_dir_fd, reason="component fd walk needs dir_fd support"
)
@pytest.mark.parametrize("suffix", ["download", "content"])
async def test_output_serving_rejects_directory_symlink_swap_after_check(
    runtime, tmp_path, monkeypatch, suffix
):
    async with client_for(runtime, ScriptedModel(responses=[])) as (client, app):
        root = await _started_session(runtime, app)
        (root / "sub").mkdir()
        (root / "sub" / "data.bin").write_bytes(b"session-data")
        foreign = tmp_path / "foreign"
        foreign.mkdir()
        (foreign / "data.bin").write_bytes(b"foreign-data")
        # After the check passes, a symlink lands on the directory component.
        _swap_after_check(root, root / "sub", foreign, monkeypatch)
        response = await client.get(
            f"/api/v1/sessions/one/outputs/{suffix}", params={"path": "sub/data.bin"}
        )
        # The swapped-in symlink is never followed: no foreign bytes, 404.
        assert response.status_code == 404
        assert b"foreign-data" not in response.content


@pytest.mark.skipif(
    os.open not in os.supports_dir_fd, reason="component fd walk needs dir_fd support"
)
@pytest.mark.parametrize("suffix", ["download", "content"])
async def test_output_serving_rejects_file_symlink_swap_after_check(
    runtime, tmp_path, monkeypatch, suffix
):
    async with client_for(runtime, ScriptedModel(responses=[])) as (client, app):
        root = await _started_session(runtime, app)
        (root / "data.bin").write_bytes(b"session-data")
        outside = tmp_path / "outside.bin"
        outside.write_bytes(b"foreign-data")
        # After the check passes, the file itself becomes a symlink.
        _swap_after_check(root, root / "data.bin", outside, monkeypatch)
        response = await client.get(
            f"/api/v1/sessions/one/outputs/{suffix}", params={"path": "data.bin"}
        )
        assert response.status_code == 404
        assert b"foreign-data" not in response.content


@pytest.mark.skipif(
    os.open not in os.supports_dir_fd, reason="component fd walk needs dir_fd support"
)
async def test_output_preview_rejects_symlink_swap_after_check(runtime, tmp_path, monkeypatch):
    async with client_for(runtime, ScriptedModel(responses=[])) as (client, app):
        root = await _started_session(runtime, app)
        (root / "report.md").write_text("session-content")
        outside = tmp_path / "outside.md"
        outside.write_text("foreign-content")
        # After the check passes, the previewed file becomes a symlink.
        _swap_after_check(root, root / "report.md", outside, monkeypatch)
        response = await client.get(
            "/api/v1/sessions/one/outputs/preview", params={"path": "report.md"}
        )
        assert response.status_code == 404
        assert "foreign-content" not in response.text


def _fs_compares_case_insensitively(base) -> bool:
    probe = base / "case-probe.txt"
    probe.write_text("x")
    return (base / "CASE-PROBE.TXT").exists()


@pytest.mark.skipif(os.name == "nt", reason="folding branches are checked via monkeypatch")
def test_is_internal_matches_case_aliases_only_on_folding_platforms(monkeypatch):
    # macOS folds filenames, so every spelling of the internal directories is
    # internal there; Linux compares bytes, so only the exact spelling is.
    monkeypatch.setattr(sys, "platform", "darwin")
    assert outputs._is_internal(("Artifacts", "Conversation_History", "x.json"))
    assert outputs._is_internal(("artifacts", "conversation_history"))
    assert not outputs._is_internal(("artifacts",))
    assert not outputs._is_internal(("business", "conversation_history"))
    monkeypatch.setattr(sys, "platform", "linux")
    assert not outputs._is_internal(("Artifacts", "Conversation_History"))
    assert outputs._is_internal(("artifacts", "conversation_history", "x"))


async def test_output_read_routes_reject_internal_directory_case_aliases(runtime, tmp_path):
    """Internal outputs must stay hidden under any casing on folding volumes."""
    if not _fs_compares_case_insensitively(tmp_path):
        pytest.skip("filesystem compares filenames case-sensitively")
    async with client_for(runtime, ScriptedModel(responses=[])) as (client, app):
        root = await _started_session(runtime, app)
        internal = root / "artifacts" / "conversation_history"
        internal.mkdir(parents=True)
        (internal / "history.json").write_text("session-history")
        (root / "business.md").write_text("business")
        alias = "Artifacts/Conversation_History/history.json"
        for url in (
            "/api/v1/sessions/one/outputs/download",
            "/api/v1/sessions/one/outputs/content",
            "/api/v1/sessions/one/outputs/preview",
        ):
            response = await client.get(url, params={"path": alias})
            assert response.status_code == 404, url
            assert "session-history" not in response.text
        by_path = await client.get(f"/api/v1/sessions/one/outputs/content/{alias}")
        assert by_path.status_code == 404
        assert "session-history" not in by_path.text
        # Case variants of business files resolve to the same file, as always.
        served = await client.get(
            "/api/v1/sessions/one/outputs/download", params={"path": "Business.md"}
        )
        assert served.status_code == 200
        assert served.text == "business"


@pytest.mark.parametrize(
    "path",
    ["C:plain.txt", "sub/C:plain.txt", "sub/C:/plain.txt", "sub/C:x/y.txt", "Z:hidden"],
)
async def test_output_routes_reject_windows_drive_components(runtime, monkeypatch, path):
    """A drive letter in any component would reset joinpath out of outputs."""
    monkeypatch.setattr(outputs, "_WINDOWS", True)
    async with client_for(runtime, ScriptedModel(responses=[])) as (client, app):
        await _started_session(runtime, app)
        response = await client.get("/api/v1/sessions/one/outputs/download", params={"path": path})
        assert response.status_code == 400


@pytest.mark.skipif(os.name == "nt", reason="colons are drive letters on Windows")
async def test_output_routes_keep_posix_colon_filenames(runtime):
    async with client_for(runtime, ScriptedModel(responses=[])) as (client, app):
        root = await _started_session(runtime, app)
        (root / "notes:2026.txt").write_text("colon")
        for suffix in ("download", "content", "preview"):
            response = await client.get(
                f"/api/v1/sessions/one/outputs/{suffix}", params={"path": "notes:2026.txt"}
            )
            assert response.status_code == 200, suffix


def _flatten_errors(error):
    if isinstance(error, BaseExceptionGroup):
        return [sub for item in error.exceptions for sub in _flatten_errors(item)]
    return [error]


async def test_output_serving_aborts_when_file_truncates_mid_transfer(runtime):
    """An in-place truncation must abort instead of spinning on empty reads."""
    async with client_for(runtime, ScriptedModel(responses=[])) as (_client, app):
        root = await _started_session(runtime, app)
        target = root / "shrunk.bin"
        target.write_bytes(b"abcdef")

        def shrink_file():
            with open(target, "r+b") as handle:
                handle.truncate(2)

        async with _hooked_client(app, shrink_file) as client:
            with pytest.raises(Exception) as caught:
                await asyncio.wait_for(
                    client.get(
                        "/api/v1/sessions/one/outputs/download",
                        params={"path": "shrunk.bin"},
                        headers={"Range": "bytes=0-1,4-5"},
                    ),
                    timeout=10,
                )
        assert any(
            isinstance(error, outputs._TransferAborted) for error in _flatten_errors(caught.value)
        )


class _CountingFile:
    """File wrapper counting bytes read and observing close (test seam)."""

    def __init__(self, path):
        self._file = open(path, "rb")
        self.read_bytes = 0
        self.closed = False

    def fileno(self):
        return self._file.fileno()

    def read(self, size=-1):
        data = self._file.read(size)
        self.read_bytes += len(data)
        return data

    def seek(self, offset, whence=0):
        return self._file.seek(offset, whence)

    def close(self):
        self.closed = True
        self._file.close()


async def test_opened_file_response_stops_reading_after_client_disconnect(tmp_path):
    """A cancelled transfer stops reading the file and closes the handle."""
    target = tmp_path / "big.bin"
    total = 300_000
    target.write_bytes(b"x" * total)
    stream = _CountingFile(target)
    response = outputs._OpenedFileResponse(stream, target)
    first_body = asyncio.Event()
    bodies = 0

    async def receive():
        # Park like a real server until the first chunk is on the wire; the
        # client is gone right after (Esc on a large download).
        await first_body.wait()
        return {"type": "http.disconnect"}

    async def send(message):
        nonlocal bodies
        if message["type"] == "http.response.body" and message.get("body"):
            bodies += 1
            first_body.set()

    scope = {"type": "http", "method": "GET", "headers": []}
    await asyncio.wait_for(response(scope, receive, send), timeout=10)
    assert stream.closed
    # The transfer stopped early: 300k = 5 full chunks, most never read.
    assert stream.read_bytes < total
    assert bodies <= 2


async def test_opened_file_response_aborts_and_closes_when_file_shrinks(tmp_path):
    """Shrinkage mid-range aborts the response and still closes the handle."""
    target = tmp_path / "shrunk.bin"
    target.write_bytes(b"abcdef")
    stream = _CountingFile(target)
    response = outputs._OpenedFileResponse(stream, target)
    parked = asyncio.Event()
    calls = {"count": 0}

    async def receive():
        calls["count"] += 1
        if calls["count"] == 1:
            return {"type": "http.request", "body": b"", "more_body": False}
        await parked.wait()  # never set; cancelled at group exit
        return {"type": "http.disconnect"}

    async def send(message):
        if message["type"] == "http.response.start":
            with open(target, "r+b") as handle:
                handle.truncate(2)

    scope = {"type": "http", "method": "GET", "headers": [(b"range", b"bytes=0-1,4-5")]}
    with pytest.raises(Exception) as caught:
        await asyncio.wait_for(response(scope, receive, send), timeout=10)
    assert any(
        isinstance(error, outputs._TransferAborted) for error in _flatten_errors(caught.value)
    )
    assert stream.closed
