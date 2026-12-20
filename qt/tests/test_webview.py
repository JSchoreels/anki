# Copyright: Anki Software, LLC and contributors
# License: GNU AGPL, version 3 or later; http://www.gnu.org/licenses/agpl.html

from __future__ import annotations

from collections.abc import Iterator
from typing import cast
from unittest.mock import MagicMock

import pytest
from pytest_mock import MockerFixture

from anki.collection import OpChanges
from aqt.qt import QMessageBox, Qt, QWebEngineUrlRequestInfo, QWidget
from aqt.webview import AnkiWebPage, AnkiWebView, AuthInterceptor, _js_dialog

ResourceType = QWebEngineUrlRequestInfo.ResourceType


def test_operation_from_own_window_is_not_forwarded_to_webview() -> None:
    webview = MagicMock()
    webview.parentWidget.return_value = object()
    own_window = object()
    webview.window.return_value = own_window

    AnkiWebView.on_operation_did_execute(webview, OpChanges(), own_window)

    webview.eval.assert_not_called()


def test_operation_from_other_window_is_forwarded_to_webview() -> None:
    webview = MagicMock()
    webview.parentWidget.return_value = object()
    webview.window.return_value = object()
    changes = OpChanges()
    changes.note_text = True

    AnkiWebView.on_operation_did_execute(webview, changes, object())

    webview.eval.assert_called_once()


@pytest.mark.parametrize(
    ("enabled", "internal", "resource_type", "method", "authorized"),
    [
        (True, True, ResourceType.ResourceTypeXhr, b"POST", True),
        (True, True, ResourceType.ResourceTypeXhr, b"GET", False),
        (True, True, ResourceType.ResourceTypeSubFrame, b"POST", False),
        (True, True, ResourceType.ResourceTypeSubFrame, b"GET", False),
        (True, False, ResourceType.ResourceTypeXhr, b"POST", False),
        (False, True, ResourceType.ResourceTypeXhr, b"POST", False),
    ],
)
def test_auth_interceptor_only_authorizes_internal_post_requests_from_xhr(
    monkeypatch, enabled, internal, resource_type, method, authorized
) -> None:
    from aqt import mediasrv, webview

    monkeypatch.setattr(webview, "_is_internal_url", lambda _: internal)
    request = MagicMock()
    request.resourceType.return_value = resource_type
    request.requestMethod.return_value = method

    AuthInterceptor(api_enabled=enabled).interceptRequest(request)

    if authorized:
        request.setHttpHeader.assert_called_once_with(
            b"Authorization", f"Bearer {mediasrv._APIKEY}".encode("utf-8")
        )
    else:
        request.setHttpHeader.assert_not_called()


@pytest.fixture
def page() -> AnkiWebPage:
    return cast(AnkiWebPage, MagicMock(spec=AnkiWebPage))


def test_rwkv_dashboard_gets_api_access_while_card_preview_stays_restricted(
    mocker: MockerFixture, page: AnkiWebPage
) -> None:
    from aqt.webview import AnkiWebViewKind

    authorized = mocker.patch("aqt.webview._profile_with_api_access")
    restricted = mocker.patch("aqt.webview._profile_without_api_access")

    dashboard = AnkiWebPage._profileForPage(page, AnkiWebViewKind.RWKV_DASHBOARD)
    preview = AnkiWebPage._profileForPage(page, AnkiWebViewKind.PREVIEWER)

    assert dashboard is authorized
    assert preview is restricted


@pytest.fixture
def mw(mocker: MockerFixture, qapp) -> Iterator[MagicMock]:
    mw = mocker.patch("aqt.mw")
    window = QWidget()
    mw.app.activeWindow.return_value = window
    yield mw
    window.deleteLater()


def test_js_dialog_shows_markup_as_literal_text(mw) -> None:
    dialog = _js_dialog(
        "<b>foobar</b>", QMessageBox.StandardButton.Ok, QMessageBox.Icon.Information
    )
    assert dialog.textFormat() == Qt.TextFormat.PlainText


def test_alert_and_confirm_use_js_dialog(
    mocker: MockerFixture, mw, page: AnkiWebPage
) -> None:
    mocker.patch.object(QMessageBox, "exec")
    js_dialog = mocker.patch("aqt.webview._js_dialog")
    AnkiWebPage.javaScriptAlert(page, None, "foobar")
    js_dialog.assert_called_once()
    js_dialog.reset_mock()
    AnkiWebPage.javaScriptConfirm(page, None, "foobar")
    js_dialog.assert_called_once()
