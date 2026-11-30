# Copyright: Anki Software, LLC and contributors
# License: GNU AGPL, version 3 or later; http://www.gnu.org/licenses/agpl.html

"""Tests for mediasrv security utilities."""

from __future__ import annotations

import os
import socket
import tempfile
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

import pytest

from aqt.mediasrv import (
    TRUSTED_PAGE_CSP,
    UNTRUSTED_MEDIA_CSP,
    BundledFileRequest,
    LegacyPage,
    LocalFileRequest,
    MediaServer,
    NotFound,
    PageContext,
    UnsafePathException,
    _editor_content_security_policy,
    _extract_addon_request,
    _handle_builtin_file_request,
    _handle_local_file_request,
    _legacy_editor_content_security_policy,
    _rwkv_raw_backend_mutation_note_ids,
    _should_log_request,
    _untrusted_sveltekit_content_security_policy,
    ensure_safe_path,
    get_sveltekit_route,
    is_localhost_origin,
    legacy_page_data,
)

RWKV_AFTER_REVIEW_UNAVAILABLE_ROW = (
    "RWKV : R After Review",
    "Again:Unavailable Hard:Unavailable Good:Unavailable Easy:Unavailable",
)
RWKV_AFTER_TEN_MINUTES_UNAVAILABLE_ROW = (
    "RWKV : R After 10min",
    "Again:Unavailable Hard:Unavailable Good:Unavailable Easy:Unavailable",
)
RWKV_AFTER_REVIEW_UNAVAILABLE_ROWS = [
    RWKV_AFTER_REVIEW_UNAVAILABLE_ROW,
    RWKV_AFTER_TEN_MINUTES_UNAVAILABLE_ROW,
]
NEXT_S90_UNAVAILABLE_ROWS = [
    (
        "RWKV Curve Next S90",
        "Again:Unavailable Hard:Unavailable Good:Unavailable Easy:Unavailable",
    ),
    (
        "FSRS Next S90",
        "Again:Unavailable Hard:Unavailable Good:Unavailable Easy:Unavailable",
    ),
]


@pytest.mark.parametrize("force", [False, True])
def test_deck_options_cache_build_requests_only_rwkv_state(monkeypatch, force) -> None:
    from aqt import mediasrv

    mw = object()
    monkeypatch.setattr("aqt.mw", mw)
    with mock.patch("aqt.rwkv_scheduler.build_rwkv_state_cache_with_progress") as build:
        action = (
            mediasrv.force_build_rwkv_state_cache
            if force
            else mediasrv.build_rwkv_state_cache
        )
        assert action() == b""
    build.assert_called_once_with(
        mw,
        **({"force_rebuild": True} if force else {}),
        record_retrievability_cache=False,
    )


def test_deck_options_calibration_action_prepares_historical_predictions(
    monkeypatch,
) -> None:
    from aqt import mediasrv

    mw = object()
    monkeypatch.setattr("aqt.mw", mw)
    with mock.patch(
        "aqt.rwkv_scheduler.prepare_rwkv_calibration_data_with_progress"
    ) as prepare:
        assert mediasrv.recompute_rwkv_calibration_data() == b""
    prepare.assert_called_once_with(mw)


def test_media_server_shutdown_closes_listener_and_client_buffers(
    caplog: pytest.LogCaptureFixture,
) -> None:
    from waitress import create_server
    from waitress.buffers import ReadOnlyFileBasedBuffer
    from waitress.channel import HTTPChannel

    media_server = MediaServer(mock.Mock())
    media_server.server = create_server(lambda env, start: [], host="127.0.0.1", port=0)
    server = media_server.server
    client_socket, peer_socket = socket.socketpair()
    output = tempfile.TemporaryFile()
    try:
        channel = HTTPChannel(
            server, client_socket, ("127.0.0.1", 0), server.adj, map=server._map
        )
        channel.outbufs.append(ReadOnlyFileBasedBuffer(output))

        media_server.shutdown()

        assert not server._map
        assert not channel.connected
        assert output.closed
        assert "unhandled close event" not in caplog.text
    finally:
        media_server.shutdown()
        client_socket.close()
        peer_socket.close()
        output.close()


def test_rwkv_raw_backend_mutation_scopes() -> None:
    from anki import image_occlusion_pb2, notes_pb2

    update_notes = notes_pb2.UpdateNotesRequest(
        notes=[notes_pb2.Note(id=10), notes_pb2.Note(id=20)]
    )
    update_image = image_occlusion_pb2.UpdateImageOcclusionNoteRequest(note_id=30)

    assert _rwkv_raw_backend_mutation_note_ids("add_note", b"") == ()
    assert _rwkv_raw_backend_mutation_note_ids("add_image_occlusion_note", b"") == ()
    assert _rwkv_raw_backend_mutation_note_ids(
        "update_notes",
        update_notes.SerializeToString(),
    ) == (10, 20)
    assert _rwkv_raw_backend_mutation_note_ids(
        "update_image_occlusion_note",
        update_image.SerializeToString(),
    ) == (30,)
    assert _rwkv_raw_backend_mutation_note_ids("remove_notes", b"") is None


class TestEnsureSafePath:
    def setup_method(self) -> None:
        self.tmpdir = tempfile.mkdtemp()
        subdir = Path(self.tmpdir) / "sub"
        subdir.mkdir()
        (subdir / "file.txt").write_text("ok")

    def test_valid_subpath(self) -> None:
        result = ensure_safe_path(self.tmpdir, "sub/file.txt")
        assert result == os.path.join(os.path.realpath(self.tmpdir), "sub", "file.txt")

    def test_rejects_parent_traversal(self) -> None:
        with pytest.raises(UnsafePathException):
            ensure_safe_path(self.tmpdir, "../etc/passwd")

    def test_rejects_double_traversal(self) -> None:
        with pytest.raises(UnsafePathException):
            ensure_safe_path(self.tmpdir, "sub/../../etc/passwd")

    def test_rejects_absolute_path_escape(self) -> None:
        with pytest.raises(UnsafePathException):
            ensure_safe_path(self.tmpdir, "/etc/passwd")

    def test_rejects_base_dir_itself(self) -> None:
        with pytest.raises(UnsafePathException):
            ensure_safe_path(self.tmpdir, ".")

    def test_rejects_empty_path(self) -> None:
        with pytest.raises(UnsafePathException):
            ensure_safe_path(self.tmpdir, "")

    def test_accepts_pathlib_args(self) -> None:
        result = ensure_safe_path(Path(self.tmpdir), Path("sub/file.txt"))
        assert result.endswith(os.path.join("sub", "file.txt"))

    def test_normalizes_redundant_separators(self) -> None:
        result = ensure_safe_path(self.tmpdir, "sub///file.txt")
        assert result == os.path.join(os.path.realpath(self.tmpdir), "sub", "file.txt")

    def test_rejects_traversal_after_normalization(self) -> None:
        with pytest.raises(UnsafePathException):
            ensure_safe_path(self.tmpdir, "sub/../../../etc/passwd")


class TestIsLocalhostOrigin:
    @pytest.mark.parametrize(
        "origin",
        [
            "http://127.0.0.1:40000",
            "http://localhost:40000",
            "http://[::1]:40000",
            "https://127.0.0.1:40000",
            "https://localhost:40000",
            "https://[::1]:40000",
            "http://127.0.0.1",
            "http://localhost",
            "http://[::1]",
            "http://127.0.0.1/",
            "http://localhost/path",
        ],
    )
    def test_allowed_origins(self, origin: str) -> None:
        assert is_localhost_origin(origin) is True

    @pytest.mark.parametrize(
        "origin",
        [
            "http://evil.com",
            "http://127.0.0.1.evil.com",
            "http://localhost.evil.com",
            "http://evil.com:127.0.0.1",
            "http://notlocalhost:40000",
            "https://evil.com",
            "",
        ],
    )
    def test_rejected_origins(self, origin: str) -> None:
        assert is_localhost_origin(origin) is False


class TestGetSveltekitRoute:
    def test_dynamic_desired_retention_plot_is_internal_page(self) -> None:
        assert (
            get_sveltekit_route("dynamic-desired-retention-plot")
            == "dynamic-desired-retention-plot"
        )
        assert (
            get_sveltekit_route("dynamic-desired-retention-plot/_app/start.js")
            == "dynamic-desired-retention-plot"
        )


class TestRequestLogging:
    def test_latest_progress_polling_is_not_logged(self) -> None:
        assert not _should_log_request("_anki/latestProgress")

    def test_regular_requests_are_logged(self) -> None:
        assert _should_log_request("_anki/evaluateParamsLegacy")


class TestGraphs:
    @pytest.mark.parametrize(
        ("status", "expected_header"),
        [
            ("PENDING", "1"),
            ("READY", None),
        ],
    )
    def test_graphs_sets_rwkv_pending_header(
        self,
        monkeypatch: pytest.MonkeyPatch,
        status: str,
        expected_header: str | None,
    ) -> None:
        import aqt
        from anki.stats_pb2 import GraphsRequest
        from aqt.mediasrv import RWKV_STATS_PENDING_HEADER, app, graphs
        from aqt.rwkv_scheduler import RwkvStatsPreparationStatus

        calls: list[str] = []

        def prepare(
            reviewer: object, search: str, *, wait_for_warmup: bool
        ) -> RwkvStatsPreparationStatus:
            assert not wait_for_warmup
            calls.append(search)
            return getattr(RwkvStatsPreparationStatus, status)

        monkeypatch.setattr(aqt, "mw", SimpleNamespace(col=object()), raising=False)
        monkeypatch.setattr(
            "aqt.rwkv_scheduler.prepare_stats_retrievability_scores",
            prepare,
        )
        monkeypatch.setattr(
            "aqt.mediasrv.raw_backend_request",
            lambda endpoint: lambda: b"graph-data",
        )

        data = GraphsRequest(search="rated:7", days=365).SerializeToString()
        with app.test_request_context(data=data):
            response = graphs()

        assert calls == ["rated:7"]
        assert response.get_data() == b"graph-data"
        assert response.headers.get("Content-Type") == "application/binary"
        assert response.headers.get(RWKV_STATS_PENDING_HEADER) == expected_header


def _make_media_file(tmpdir: str, filename: str, content: bytes = b"test") -> str:
    path = os.path.join(tmpdir, filename)
    with open(path, "wb") as f:
        f.write(content)
    return filename


def _get_csp(response) -> str | None:
    return response.headers.get("Content-Security-Policy")


def _csp_directives(csp: str) -> dict[str, str]:
    directives = {}
    for part in csp.split(";"):
        name, _, value = part.strip().partition(" ")
        directives[name] = value
    return directives


class TestMediaFileCSP:
    """CSP headers on media file responses should block script execution."""

    @pytest.mark.parametrize("doctype", ["html", "svg"])
    def test_doc_has_csp_header(self, doctype: str) -> None:
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmpdir:
            fname = _make_media_file(
                tmpdir, f"test.{doctype}", f"<{doctype}></{doctype}>".encode()
            )
            req = LocalFileRequest(root=tmpdir, path=fname)
            from aqt.mediasrv import app

            with app.test_request_context():
                resp = _handle_local_file_request(req)
            csp = _get_csp(resp)
            assert csp is not None, f"{doctype} response must have CSP header"

    def test_csp_blocks_connect_to_local_api(self) -> None:
        """Scripts must not be able to fetch() the local /_anki/ API.

        Even if script-src somehow gets relaxed in the future, connect-src
        should not allow http: (which includes http://127.0.0.1).
        """
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmpdir:
            fname = _make_media_file(tmpdir, "test.svg", b"<svg></svg>")
            req = LocalFileRequest(root=tmpdir, path=fname)
            from aqt.mediasrv import app

            with app.test_request_context():
                resp = _handle_local_file_request(req)
            csp = _get_csp(resp)
            assert csp is not None

            directives = _csp_directives(csp)
            connect_src = directives.get("connect-src", directives.get("default-src"))
            assert connect_src == "'none'", (
                f"CSP must not allow connections (enables local API access): {csp}"
            )

    def test_untrusted_media_is_sandboxed(self) -> None:
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmpdir:
            fname = _make_media_file(tmpdir, "test.svg", b"<svg></svg>")
            req = LocalFileRequest(root=tmpdir, path=fname)
            from aqt.mediasrv import app

            with app.test_request_context():
                resp = _handle_local_file_request(req)
            csp = _get_csp(resp)
            assert csp == UNTRUSTED_MEDIA_CSP

            directives = _csp_directives(csp)
            assert directives["default-src"] == "'none'"
            assert directives["script-src"] == "'none'"
            assert directives["connect-src"] == "'none'"
            assert directives["object-src"] == "'none'"
            assert directives["frame-src"] == "'none'"
            assert directives["child-src"] == "'none'"
            assert directives["base-uri"] == "'none'"
            assert directives["form-action"] == "'none'"
            assert directives["sandbox"] == "allow-same-origin"
            assert "frame-ancestors" not in directives

    def test_untrusted_media_can_load_its_own_presentation(self) -> None:
        """Media embedded via <object>/<iframe> is a document of its own, and has to
        be able to load the stylesheets/images/fonts stored next to it."""
        directives = _csp_directives(UNTRUSTED_MEDIA_CSP)

        assert directives["style-src"] == "'self' 'unsafe-inline'"
        assert directives["img-src"] == "'self'"
        assert directives["font-src"] == "'self'"
        assert directives["media-src"] == "'self'"

        # ...but only passive resources, and only from our own server, so that
        # cards can neither execute code nor phone home
        for directive in ("script-src", "connect-src", "object-src", "frame-src"):
            assert directives[directive] == "'none'"
        for name, value in directives.items():
            assert not any(
                remote in value for remote in ("http:", "https:", "data:", "*")
            ), f"{name} must not allow remote sources: {value}"

    def test_trusted_local_file_does_not_get_untrusted_media_csp(self) -> None:
        """Add-on exports use LocalFileRequest too, but should not be sandboxed."""
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmpdir:
            fname = _make_media_file(tmpdir, "addon.html", b"<html></html>")
            req = LocalFileRequest(root=tmpdir, path=fname, untrusted=False)
            from aqt.mediasrv import app

            with app.test_request_context():
                resp = _handle_local_file_request(req)
            assert _get_csp(resp) is None


class TestRwkvReschedule:
    @pytest.mark.parametrize("deck_id", [None, 100])
    def test_reschedule_forwards_requested_deck_id(
        self,
        monkeypatch: pytest.MonkeyPatch,
        deck_id: int | None,
    ) -> None:
        import aqt
        from anki import decks_pb2
        from aqt.mediasrv import app, reschedule_rwkv_review_cards

        mw = object()
        calls: list[tuple[object, int | None]] = []

        def reschedule(mw_arg: object, *, deck_id: int | None = None) -> None:
            calls.append((mw_arg, deck_id))

        monkeypatch.setattr(aqt, "mw", mw, raising=False)
        monkeypatch.setattr(
            "aqt.rwkv_scheduler.reschedule_rwkv_review_cards_with_progress",
            reschedule,
        )

        data = (
            decks_pb2.DeckId(did=deck_id).SerializeToString()
            if deck_id is not None
            else b""
        )
        with app.test_request_context(data=data):
            assert reschedule_rwkv_review_cards() == b""

        assert calls == [(mw, deck_id)]


class TestCheckDynamicRequestPermissions:
    """A missing Content-type header must abort(403), not raise KeyError."""

    def test_missing_content_type_header_aborts_403(self, monkeypatch) -> None:
        from unittest import mock

        from werkzeug.exceptions import Forbidden

        import aqt
        from aqt.mediasrv import _check_dynamic_request_permissions, app

        monkeypatch.setattr(aqt, "mw", mock.Mock(), raising=False)

        with app.test_request_context(method="POST"):
            with pytest.raises(Forbidden):
                _check_dynamic_request_permissions()


class TestEditorPageCSP:
    def test_editor_csp_does_not_block_user_embeds(self) -> None:
        csp = _editor_content_security_policy(port=12345)
        directives = _csp_directives(csp)

        assert directives["script-src"] == (
            "http://127.0.0.1:12345/_anki/ http://127.0.0.1:12345/_addons/"
        )
        assert "object-src" not in directives
        assert "frame-src" not in directives
        assert "child-src" not in directives
        assert "img-src" not in directives

    @pytest.mark.parametrize(
        "csp",
        [
            _legacy_editor_content_security_policy(port=12345),
            _untrusted_sveltekit_content_security_policy(12345, "'sha256-abc='"),
        ],
    )
    def test_editor_csp_blocks_navigation_and_framing(self, csp: str) -> None:
        """Field content must not navigate the editor webview via a form, and
        the editor itself must not be framed by other pages."""
        directives = _csp_directives(csp)
        assert directives["form-action"] == "'none'"
        assert directives["frame-ancestors"] == "'none'"

    @pytest.mark.parametrize(
        "csp",
        [
            _legacy_editor_content_security_policy(port=12345),
            _untrusted_sveltekit_content_security_policy(12345, "'sha256-abc='"),
        ],
    )
    def test_editor_csp_keeps_base_url_on_local_server(self, csp: str) -> None:
        """The page's API calls use root-relative URLs, so a <base> in field
        content must not be able to point them at another origin. The legacy
        editor injects its own same-origin <base>, so 'none' is not an option."""
        directives = _csp_directives(csp)
        assert directives["base-uri"] == "http://127.0.0.1:12345"

    def test_sveltekit_editor_csp_allows_render_script_hash(self) -> None:
        csp = _untrusted_sveltekit_content_security_policy(12345, "'sha256-abc='")
        directives = _csp_directives(csp)
        assert directives["script-src"].split() == [
            "http://127.0.0.1:12345/_anki/",
            "http://127.0.0.1:12345/_app/",
            "http://127.0.0.1:12345/_addons/",
            "'sha256-abc='",
        ]


class TestTrustedPageCSP:
    """Internal pages are only shown top-level. Refusing frame ancestors keeps
    note HTML in the editor from embedding them in the API-access profile
    (GHSA-jw6j-j4mf-8jgm)."""

    SVELTEKIT_INDEX = (
        b'<html><head><meta http-equiv="content-security-policy" '
        b"content=\"script-src 'self' 'sha256-abc='\"></head></html>"
    )

    def _mock_mw(self, monkeypatch) -> mock.Mock:
        import aqt

        mw = mock.Mock()
        mw.mediaServer.getPort.return_value = 12345
        monkeypatch.setattr(aqt, "mw", mw, raising=False)
        return mw

    def _serve_builtin(self, monkeypatch, request: BundledFileRequest, data: bytes):
        from aqt import mediasrv

        self._mock_mw(monkeypatch)
        monkeypatch.setattr(mediasrv, "_builtin_data", lambda path: data)
        with mediasrv.app.test_request_context():
            return _handle_builtin_file_request(request)

    def test_trusted_sveltekit_page_refuses_framing(self, monkeypatch) -> None:
        request = BundledFileRequest(
            "sveltekit/index.html", sveltekit_route="deck-options"
        )
        resp = self._serve_builtin(monkeypatch, request, self.SVELTEKIT_INDEX)
        assert _get_csp(resp) == TRUSTED_PAGE_CSP
        assert b"content-security-policy" not in resp.get_data()

    @pytest.mark.parametrize("route", ["editor", "image-occlusion"])
    def test_untrusted_sveltekit_page_refuses_framing(
        self, monkeypatch, route: str
    ) -> None:
        request = BundledFileRequest("sveltekit/index.html", sveltekit_route=route)
        resp = self._serve_builtin(monkeypatch, request, self.SVELTEKIT_INDEX)
        csp = _get_csp(resp)
        assert csp is not None
        directives = _csp_directives(csp)
        assert directives["form-action"] == "'none'"
        assert directives["frame-ancestors"] == "'none'"
        assert "'sha256-abc='" in directives["script-src"]

    def test_bundled_html_page_refuses_framing(self, monkeypatch) -> None:
        request = BundledFileRequest("pages/deckconfig.html")
        resp = self._serve_builtin(monkeypatch, request, b"<html></html>")
        assert _get_csp(resp) == TRUSTED_PAGE_CSP

    def test_bundled_asset_has_no_csp(self, monkeypatch) -> None:
        request = BundledFileRequest("js/foo.js")
        resp = self._serve_builtin(monkeypatch, request, b"console.log(1)")
        assert _get_csp(resp) is None

    @pytest.mark.parametrize(
        "context", [PageContext.REVIEWER, PageContext.PREVIEWER, PageContext.UNKNOWN]
    )
    def test_legacy_page_refuses_framing(self, monkeypatch, context) -> None:
        from aqt.mediasrv import app

        mw = self._mock_mw(monkeypatch)
        mw.mediaServer.get_page.return_value = LegacyPage("<html></html>", context)
        with app.test_request_context("/_anki/legacyPageData?id=1"):
            resp = legacy_page_data()
        assert _get_csp(resp) == TRUSTED_PAGE_CSP

    def test_legacy_editor_page_gets_editor_csp(self, monkeypatch) -> None:
        from aqt.mediasrv import app

        mw = self._mock_mw(monkeypatch)
        mw.mediaServer.get_page.return_value = LegacyPage(
            "<html></html>", PageContext.EDITOR
        )
        with app.test_request_context("/_anki/legacyPageData?id=1"):
            resp = legacy_page_data()
        assert _get_csp(resp) == _legacy_editor_content_security_policy(12345)


class TestBuiltinFileCaching:
    @pytest.mark.parametrize(
        ("path", "development", "expected"),
        [
            ("js/deckbrowser.js", False, "max-age=31536000"),
            ("css/deckbrowser.css", False, "max-age=31536000"),
            ("imgs/anki-logo.svg", False, "max-age=31536000"),
            ("js/deckbrowser.js", True, None),
            ("css/deckbrowser.css", True, None),
            ("imgs/anki-logo.svg", True, None),
            ("deckbrowser.html", False, None),
            ("sveltekit/index.html", False, None),
            ("sveltekit/_app/immutable/start.js", False, "max-age=31536000"),
            ("sveltekit/_app/immutable/start.js", True, "max-age=31536000"),
        ],
    )
    def test_builtin_assets_cache_only_when_unchanged(
        self,
        monkeypatch: pytest.MonkeyPatch,
        path: str,
        development: bool,
        expected: str | None,
    ) -> None:
        from aqt import mediasrv

        monkeypatch.setattr(mediasrv, "dev_mode", development)
        monkeypatch.setattr(mediasrv, "_builtin_data", lambda path: b"asset")

        with mediasrv.app.test_request_context():
            response = _handle_builtin_file_request(BundledFileRequest(path))

        assert response.get_data() == b"asset"
        assert response.headers.get("Cache-Control") == expected
        if path.endswith(".html"):
            assert _get_csp(response) == TRUSTED_PAGE_CSP

    @pytest.mark.parametrize("untrusted", [True, False])
    def test_local_media_and_addon_assets_keep_revalidation(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, untrusted: bool
    ) -> None:
        from aqt import mediasrv

        monkeypatch.setattr(mediasrv, "dev_mode", False)
        (tmp_path / "addon.js").write_bytes(b"asset")

        with mediasrv.app.test_request_context():
            response = _handle_local_file_request(
                LocalFileRequest(str(tmp_path), "addon.js", untrusted=untrusted)
            )

        response.direct_passthrough = False
        assert response.get_data() == b"asset"
        assert response.cache_control.max_age == 0
        assert _get_csp(response) == (UNTRUSTED_MEDIA_CSP if untrusted else None)


class TestCardStats:
    @pytest.mark.parametrize(
        "deck_config",
        [
            {"id": 1, "rwkvReviewEnabled": True},
            {
                "id": 1,
                "other": {
                    "jschoreels.fsrs": {
                        "rwkv_review_enabled": True,
                    },
                },
            },
        ],
    )
    @pytest.mark.parametrize("busy", [False, True])
    def test_card_info_includes_rwkv_diagnostics_without_reviewer_cache(
        self,
        monkeypatch: pytest.MonkeyPatch,
        deck_config: dict[str, object],
        busy: bool,
    ) -> None:
        import aqt
        from anki.stats_pb2 import CardStatsResponse
        from aqt.mediasrv import app, card_stats
        from aqt.rwkv_scheduler import (
            RwkvIntervalOverride,
            RwkvReviewPrediction,
            set_reviewer_backend,
        )

        card = SimpleNamespace(id=123, did=10)
        response = CardStatsResponse(card_id=123)

        class Backend:
            def predict_review(
                self,
                *,
                reviewer: object,
                card: object,
            ) -> RwkvReviewPrediction:
                return RwkvReviewPrediction(
                    retrievability=0.61,
                    interval_overrides=RwkvIntervalOverride(
                        again=1,
                        hard=2,
                        good=4,
                        easy=8,
                    ),
                )

            def review_answered(
                self,
                *,
                reviewer: object,
                card: object,
                ease: int,
            ) -> None:
                pass

        class RawBackend:
            def card_stats_raw(self, data: bytes) -> bytes:
                return response.SerializeToString()

        class Decks:
            def config_dict_for_deck_id(self, deck_id: int) -> dict[str, object]:
                assert deck_id == 10
                return deck_config

        class Collection:
            _backend = RawBackend()
            decks = Decks()

            def get_card(self, card_id: int) -> object:
                assert card_id == 123
                return card

        collection = Collection()
        mw = SimpleNamespace(col=collection)
        reviewer = SimpleNamespace(mw=mw)
        mw.reviewer = reviewer

        previous = set_reviewer_backend(Backend())
        try:
            monkeypatch.setattr(aqt, "mw", mw)
            if busy:

                @contextmanager
                def busy_access(**_kwargs):
                    yield None

                monkeypatch.setattr(
                    aqt.rwkv_scheduler,
                    "_try_reviewer_backend_prediction_access",
                    busy_access,
                )
            with app.test_request_context(data=b""):
                raw_output = card_stats()
        finally:
            set_reviewer_backend(previous)

        output = CardStatsResponse()
        output.ParseFromString(raw_output)

        assert output.rwkv_retry_pending is busy
        assert [(row.label, row.value) for row in output.extra_rows] == [
            ("RWKV computed R", "Unavailable" if busy else "61%"),
            ("Retrievability source", "SM2 (RWKV unavailable)" if busy else "RWKV"),
            *NEXT_S90_UNAVAILABLE_ROWS,
            *RWKV_AFTER_REVIEW_UNAVAILABLE_ROWS,
        ]

    def test_card_info_reports_rwkv_unavailable_when_backend_missing(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        import aqt
        from anki.stats_pb2 import CardStatsResponse
        from aqt.mediasrv import app, card_stats
        from aqt.rwkv_scheduler import set_reviewer_backend

        card = SimpleNamespace(id=123, did=10)
        response = CardStatsResponse(card_id=123)
        response.memory_state.stability = 1.0

        class RawBackend:
            def card_stats_raw(self, data: bytes) -> bytes:
                return response.SerializeToString()

        class Decks:
            def config_dict_for_deck_id(self, deck_id: int) -> dict[str, object]:
                assert deck_id == 10
                return {"id": 1, "rwkvReviewEnabled": True}

        class Collection:
            _backend = RawBackend()
            decks = Decks()

            def get_card(self, card_id: int) -> object:
                assert card_id == 123
                return card

        monkeypatch.delenv("ANKI_RWKV_BENCHMARK_PATH", raising=False)
        monkeypatch.delenv("ANKI_RWKV_MODEL_PATH", raising=False)
        monkeypatch.setattr("aqt.rwkv_scheduler.embedded_rwkv_model_path", lambda: None)
        monkeypatch.setattr(aqt, "mw", SimpleNamespace(col=Collection()))
        previous = set_reviewer_backend(None)
        try:
            with app.test_request_context(data=b""):
                raw_output = card_stats()
        finally:
            set_reviewer_backend(previous)

        output = CardStatsResponse()
        output.ParseFromString(raw_output)

        assert not output.rwkv_retry_pending
        assert [(row.label, row.value) for row in output.extra_rows] == [
            ("RWKV computed R", "Unavailable"),
            ("Retrievability source", "FSRS (RWKV backend unavailable)"),
            *NEXT_S90_UNAVAILABLE_ROWS,
            *RWKV_AFTER_REVIEW_UNAVAILABLE_ROWS,
        ]

    def test_card_info_includes_rwkv_answer_time_curve(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        import aqt
        from anki.stats_pb2 import CardStatsResponse
        from aqt.mediasrv import app, card_stats
        from aqt.rwkv_scheduler import RwkvCardInfo

        class RawBackend:
            def card_stats_raw(self, data: bytes) -> bytes:
                return CardStatsResponse(card_id=123).SerializeToString()

        class Collection:
            _backend = RawBackend()

            def get_card(self, card_id: int) -> object:
                assert card_id == 123
                return object()

        monkeypatch.setattr(aqt, "mw", SimpleNamespace(col=Collection()))
        monkeypatch.setattr(
            aqt.rwkv_scheduler, "has_reviewer_prediction", lambda _r: True
        )
        monkeypatch.setattr(
            aqt.rwkv_scheduler,
            "rwkv_card_info",
            lambda **_kwargs: RwkvCardInfo(
                [("RWKV : Time Under (if Good)", "2s:50%")],
                [(0, 0, 0, 0), (2, 0.31, 0.2, 0.07), (4, 0.48, 0.3, 0.08)],
            ),
        )
        with app.test_request_context(data=b""):
            raw_output = card_stats()

        output = CardStatsResponse()
        output.ParseFromString(raw_output)
        assert [(row.label, row.value) for row in output.extra_rows] == [
            ("RWKV : Time Under (if Good)", "2s:50%")
        ]
        assert [point.seconds for point in output.rwkv_answer_time_recall] == [0, 2, 4]
        assert [
            point.recall for point in output.rwkv_answer_time_recall
        ] == pytest.approx([0, 0.31, 0.48])
        assert [
            point.good for point in output.rwkv_answer_time_recall
        ] == pytest.approx([0, 0.2, 0.3])
        assert [
            point.easy for point in output.rwkv_answer_time_recall
        ] == pytest.approx([0, 0.07, 0.08])

    def test_card_info_hook_can_append_rows(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        import aqt
        from anki.stats_pb2 import CardStatsResponse
        from aqt import gui_hooks
        from aqt.browser.card_info import CardInfoRow
        from aqt.mediasrv import app, card_stats

        card = object()
        response = CardStatsResponse(card_id=123)

        class Backend:
            def card_stats_raw(self, data: bytes) -> bytes:
                return response.SerializeToString()

        class Collection:
            _backend = Backend()

            def get_card(self, card_id: int) -> object:
                assert card_id == 123
                return card

        def add_row(rows: list[CardInfoRow], hook_card: object) -> None:
            assert hook_card is card
            rows.append(CardInfoRow(label="Dynamic DR", value="0.71"))

        monkeypatch.setattr(aqt, "mw", SimpleNamespace(col=Collection()))
        gui_hooks.card_info_will_add_rows.append(add_row)
        try:
            with app.test_request_context(data=b""):
                raw_output = card_stats()
        finally:
            gui_hooks.card_info_will_add_rows.remove(add_row)

        output = CardStatsResponse()
        output.ParseFromString(raw_output)

        assert len(output.extra_rows) == 1
        assert output.extra_rows[0].label == "Dynamic DR"
        assert output.extra_rows[0].value == "0.71"


class TestAddonRequestExtraction:
    def _mock_mw(self, monkeypatch) -> mock.Mock:
        import aqt

        mw = mock.Mock()
        mw.addonManager.getWebExports.return_value = "bar"
        mw.addonManager.addonsFolder.return_value = "addons2"
        monkeypatch.setattr(aqt, "mw", mw, raising=False)
        return mw

    def test_only_addons_prefix_matched(self, monkeypatch) -> None:
        self._mock_mw(monkeypatch)
        assert _extract_addon_request("_addons/foo/bar") == LocalFileRequest(
            root="addons2", path="foo/bar", untrusted=False
        )
        assert _extract_addon_request("_anki/foo/bar") is None

    def test_no_fallback(self, monkeypatch) -> None:
        """If the prefix matches but other conditions don't apply (e.g., no pattern matches), NotFound should be returned."""
        mw = self._mock_mw(monkeypatch)

        # Add-on manager is not set
        manager = mw.addonManager
        del mw.addonManager
        assert isinstance(_extract_addon_request("_addons/foo/bar"), NotFound)
        mw.addonManager = manager

        # No subpath
        assert isinstance(_extract_addon_request("_addons/"), NotFound)

        # Empty add-on name
        assert isinstance(_extract_addon_request("_addons//bar"), NotFound)

        # No pattern
        mw.addonManager.getWebExports.return_value = ""
        assert isinstance(_extract_addon_request("_addons/foo/bar"), NotFound)

        # No matching pattern
        mw.addonManager.getWebExports.return_value = "bar"
        assert isinstance(_extract_addon_request("_addons/foo/baz"), NotFound)


class TestAddonPathTraversal:
    """/_addons/ URLs that match no add-on must not fall through to collection
    media."""

    def _get(self, monkeypatch, media_dir: str, url: str):
        import aqt
        from aqt.mediasrv import app

        mw = mock.Mock()
        mw.addonManager.getWebExports.return_value = None
        mw.col.media.dir.return_value = media_dir
        monkeypatch.setattr(aqt, "mw", mw, raising=False)
        client = app.test_client()
        return client.get(url, base_url="http://127.0.0.1:40000")

    def test_media_file_is_served_directly(self, monkeypatch) -> None:
        """Control: the file is reachable as plain media."""
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as media_dir:
            _make_media_file(media_dir, "file.js")
            resp = self._get(monkeypatch, media_dir, "/file.js")
            assert resp.status_code == 200

    @pytest.mark.parametrize(
        "url",
        [
            # encoded backslash
            "/_addons/..%5cfile.js",
            # encoded slash
            "/_addons/..%2ffile.js",
            "/_addons/..%2Ffile.js",
            "/_addons/%2e%2e%2ffile.js",
            "/_addons/foo/..%2f..%2ffile.js",
        ],
    )
    def test_encoded_traversal_does_not_reach_media(
        self, monkeypatch, url: str
    ) -> None:
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as media_dir:
            _make_media_file(media_dir, "file.js")
            resp = self._get(monkeypatch, media_dir, url)
            assert resp.status_code == 404


class TestOpenLink:
    """Only https links are opened."""

    def _open_link(self, monkeypatch, url: str) -> mock.Mock:
        import aqt
        from anki import generic_pb2
        from aqt import mediasrv

        mw = mock.Mock()
        mw.taskman.run_on_main.side_effect = lambda fn: fn()
        monkeypatch.setattr(aqt, "mw", mw, raising=False)
        open_link_mock = mock.Mock()
        monkeypatch.setattr(mediasrv, "openLink", open_link_mock)
        with mediasrv.app.test_request_context(
            method="POST", data=generic_pb2.String(val=url).SerializeToString()
        ):
            mediasrv.open_link()
        return open_link_mock

    def test_opens_https_link(self, monkeypatch) -> None:
        url = "https://docs.ankiweb.net/"
        self._open_link(monkeypatch, url).assert_called_once_with(url)

    @pytest.mark.parametrize(
        "url",
        [
            "file:///etc/hosts",
            "http://example.com/",
            "javascript:alert(1)",
            "/_anki/legacyPageData?id=1",
            "",
        ],
    )
    def test_ignores_other_links(self, monkeypatch, url: str) -> None:
        self._open_link(monkeypatch, url).assert_not_called()


class TestPreviewStudySession:
    """Session Preview prepares RWKV scores for the previewed deck only."""

    def _preview(
        self,
        monkeypatch,
        *,
        source: int,
        instant_order: bool,
        with_config: bool = True,
    ) -> tuple[bytes, list[tuple[int, bool]], list[bytes]]:
        import aqt
        from anki import deck_config_pb2
        from aqt import mediasrv

        prepared: list[tuple[int, bool]] = []
        backend_calls: list[bytes] = []

        class Backend:
            def preview_study_session_raw(self, data: bytes) -> bytes:
                backend_calls.append(data)
                return b"preview-bytes"

        @contextmanager
        def fake_scores(
            mw: object,
            deck_id: int,
            *,
            instant_order: bool,
            new_gather_priority: int | None,
        ):
            assert new_gather_priority == (0 if instant_order else None)
            prepared.append((deck_id, instant_order))
            yield True

        monkeypatch.setattr(
            aqt, "mw", SimpleNamespace(col=SimpleNamespace(_backend=Backend()))
        )
        monkeypatch.setattr(
            mediasrv.aqt.rwkv_scheduler,
            "review_queue_scores_for_session_preview",
            fake_scores,
        )
        message = deck_config_pb2.PreviewStudySessionRequest(source=source)
        message.options.target_deck_id = 42
        if with_config:
            message.options.configs.add().config.rwkv_review_instant_order_enabled = (
                instant_order
            )
        with mediasrv.app.test_request_context(
            method="POST", data=message.SerializeToString()
        ):
            output = mediasrv.preview_study_session()
        return output, prepared, backend_calls

    @pytest.mark.parametrize("instant_order", [True, False])
    def test_deck_source_passes_target_and_flag(
        self, monkeypatch, instant_order: bool
    ) -> None:
        from anki import deck_config_pb2

        output, prepared, backend_calls = self._preview(
            monkeypatch,
            source=deck_config_pb2.PreviewStudySessionRequest.SOURCE_DECK,
            instant_order=instant_order,
        )

        assert output == b"preview-bytes"
        assert prepared == [(42, instant_order)]
        assert len(backend_calls) == 1

    @pytest.mark.parametrize("source_name", ["SOURCE_NUMBERED", "SOURCE_STEPS"])
    def test_other_sources_skip_preparation(
        self, monkeypatch, source_name: str
    ) -> None:
        from anki import deck_config_pb2

        output, prepared, backend_calls = self._preview(
            monkeypatch,
            source=getattr(deck_config_pb2.PreviewStudySessionRequest, source_name),
            instant_order=True,
        )

        assert output == b"preview-bytes"
        assert prepared == [(42, False)]
        assert len(backend_calls) == 1
