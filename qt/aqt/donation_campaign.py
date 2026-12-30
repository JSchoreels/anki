# Copyright: Anki Software, LLC and contributors
# License: GNU AGPL, version 3 or later; http://www.gnu.org/licenses/agpl.html

from __future__ import annotations

import re
from collections.abc import Callable
from concurrent.futures import Future
from dataclasses import dataclass
from html import escape
from html.parser import HTMLParser
from typing import TYPE_CHECKING, Any

import requests
from requests.exceptions import RequestException

from anki.httpclient import HttpClient
from anki.utils import int_time
from aqt import gui_hooks
from aqt.donation_sharing import SharingDialog, describe_sharing
from aqt.qt import (
    QApplication,
    QCheckBox,
    QDialog,
    QDialogButtonBox,
    QFrame,
    QHBoxLayout,
    QLabel,
    QLocale,
    QPushButton,
    QRect,
    QScrollArea,
    QShowEvent,
    QStyle,
    Qt,
    QToolButton,
    QVBoxLayout,
    QWidget,
    qconnect,
)
from aqt.utils import openLink, show_info, tooltip, tr

if TYPE_CHECKING:
    from anki.collection import Collection
    from aqt.main import AnkiQt

CAMPAIGN_PAGE = "https://jschoreels.github.io/anki-rwkv/donations.html"
STATUS_URL = "https://jschoreels.github.io/anki-rwkv/data/donations.json"
AUTO_UPLOAD = "donationCampaignAutomaticUpload"
# Opt-in: holds the consent wording version the donor ticked; unset means the
# donor has not allowed republishing.
PUBLIC_SHARING = "donationCampaignPublicSharing"
# Sent with every upload, ticked or not, to record which consent wording the
# donor saw. Bump it whenever the public-sharing checkbox label or its help text
# changes: a stored tick only counts for the current version.
CONSENT_TEXT_VERSION = "dx-consent-v4"
COLLECTION_ID = "donationCampaignCollectionId"
RELAY_CONSENT = "donationCampaignLargeUploadConsent"
REMINDER = "donationCampaignReminder"


def public_sharing_allowed(profile: dict[str, Any]) -> bool:
    "True only if the donor ticked the current consent wording."
    return profile.get(PUBLIC_SHARING) == CONSENT_TEXT_VERSION


def set_public_sharing(profile: dict[str, Any], allowed: bool) -> None:
    if allowed:
        profile[PUBLIC_SHARING] = CONSENT_TEXT_VERSION
    else:
        profile.pop(PUBLIC_SHARING, None)


class DropboxRequestParser(HTMLParser):
    url: str | None = None

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag == "a" and (url := dict(attrs).get("href")):
            if re.fullmatch(r"https://www\.dropbox\.com/request/[A-Za-z0-9]+/?", url):
                self.url = url


@dataclass(frozen=True)
class Campaign:
    request_url: str
    totals: tuple[int, int] | None


def ignore_netrc(session: requests.Session) -> None:
    """Keep logins from ~/.netrc (or $NETRC) out of campaign requests.

    Requests adds one to any request without auth, and again after each
    redirect. A no-op session auth stops the first; the redirect hook keeps
    only Requests' removal of credentials sent to another host. Proxies and CA
    bundles from the environment still apply, which `trust_env = False` would
    drop."""

    def keep_request(request: requests.PreparedRequest) -> requests.PreparedRequest:
        return request

    def rebuild_auth(
        prepared_request: requests.PreparedRequest, response: requests.Response
    ) -> None:
        headers = prepared_request.headers
        if "Authorization" in headers and session.should_strip_auth(
            response.request.url, prepared_request.url
        ):
            del headers["Authorization"]

    session.auth = keep_request
    session.rebuild_auth = rebuild_auth  # type: ignore[method-assign]


def _load_campaign() -> Campaign | None:
    with HttpClient() as client:
        client.timeout = 5
        ignore_netrc(client.session)
        parser = DropboxRequestParser()
        try:
            with client.get(CAMPAIGN_PAGE) as page:
                page.raise_for_status()
                parser.feed(page.text)
        except RequestException:
            return None
        if not parser.url:
            return None
        totals = None
        try:
            with client.get(STATUS_URL) as status:
                status.raise_for_status()
                data = status.json()["donations"]
                donors, reviews = data["donors_with_reviews"], data["reviews_unique"]
                if type(donors) is int and type(reviews) is int:
                    totals = (donors, reviews)
        except (RequestException, ValueError, KeyError, TypeError):
            pass  # The file request still works when the optional totals are unavailable.
        return Campaign(parser.url, totals)


def setup_campaign_menu(mw: AnkiQt) -> None:
    menu = mw.form
    sharing = menu.menuCampaign.addAction(tr.qt_misc_campaign_preferences())
    menu.menuCampaign.insertAction(menu.actionCampaignDetails, sharing)
    qconnect(sharing.triggered, lambda: SharingDialog(mw, mw).exec())

    def update() -> None:
        profile = mw.pm.profile
        available = profile is not None and bool(mw.col)
        menu.actionCampaignUpload.setEnabled(available)
        sharing.setEnabled(available)
        menu.actionStopMonthlyUploads.setEnabled(
            profile is not None and profile.get(AUTO_UPLOAD) is True
        )

    def stop_monthly() -> None:
        if (profile := mw.pm.profile) is not None:
            profile.pop(AUTO_UPLOAD, None)
            profile.pop(RELAY_CONSENT, None)
            mw.pm.save()

    qconnect(menu.menuCampaign.aboutToShow, update)
    qconnect(
        menu.actionCampaignUpload.triggered, lambda: check_campaign(mw, manual=True)
    )
    qconnect(menu.actionCampaignDetails.triggered, lambda: openLink(CAMPAIGN_PAGE))
    qconnect(menu.actionStopMonthlyUploads.triggered, stop_monthly)


def check_campaign(
    mw: AnkiQt, *, profile_ready: Future[None] | None = None, manual: bool = False
) -> None:
    # donation_transfer imports this module, so it is imported late.
    from aqt import donation_transfer

    profile = mw.pm.profile
    if profile is None:
        return
    if manual and donation_transfer.busy():
        tooltip(tr.qt_misc_campaign_upload_in_progress(), parent=mw)
        return
    due = profile.get(REMINDER, 0)
    if not manual and (due is None or due > int_time()):
        return

    def loaded(result: Future[Campaign | None]) -> None:
        campaign = result.result()
        if campaign is None:
            if manual and mw.pm.profile is profile:
                show_info(tr.qt_misc_campaign_unavailable(), parent=mw)
            return

        def prompt() -> None:
            if (
                mw.pm.profile is not profile
                or profile.get(REMINDER, 0) != due
                or mw._unload_profile_and_exit_pending
            ):
                return
            scheduled = not manual and profile.get(AUTO_UPLOAD) is True
            if not mw.isEnabled() or not (manual or mw.state == "deckBrowser"):
                # A background upload stays due until the deck browser is
                # shown again; an invitation waits for the next startup.
                if scheduled:
                    _when_deck_browser_shown(mw, prompt)
                return
            if scheduled:
                donation_transfer.prepare(mw, automatic=True, scheduled=True)
            else:
                _invite(mw, campaign)

        if profile_ready is None:
            mw.progress.single_shot(0, prompt)
        else:
            # Both completions run on the UI thread.
            profile_ready.add_done_callback(
                lambda _: mw.progress.single_shot(0, prompt)
            )

    # A network check must not block the reviewer or collection operations.
    if manual:
        mw.taskman.with_progress(
            _load_campaign, loaded, parent=mw, immediate=True, uses_collection=False
        )
    else:
        mw.taskman.run_in_background(_load_campaign, loaded, uses_collection=False)


def valid_collection_id(value: object) -> str | None:
    "The campaign ID if `value` is a UUIDv4 string."
    if isinstance(value, str) and re.fullmatch(
        r"[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}", value
    ):
        return value
    return None


def campaign_id_row(col: Collection) -> QWidget | None:
    """Shows the donor their campaign ID, to quote in a withdrawal or deletion
    request. Only displays an ID an upload already created: returns None, and
    writes nothing, when the collection has none."""
    collection_id = valid_collection_id(col.get_config(COLLECTION_ID))
    if collection_id is None:
        return None
    row = QWidget()
    row.setObjectName("campaignId")
    layout = QVBoxLayout(row)
    layout.setContentsMargins(22, 0, 0, 0)
    layout.setSpacing(4)
    line = QHBoxLayout()
    value = QLabel(tr.qt_misc_campaign_id(id=collection_id))
    value.setObjectName("campaignIdValue")
    value.setTextFormat(Qt.TextFormat.PlainText)
    value.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
    line.addWidget(value)
    copy = QPushButton(tr.qt_misc_campaign_id_copy())
    copy.setObjectName("campaignIdCopy")
    qconnect(copy.clicked, lambda: QApplication.clipboard().setText(collection_id))
    line.addWidget(copy)
    line.addStretch()
    layout.addLayout(line)
    help_text = QLabel(tr.qt_misc_campaign_id_help())
    help_text.setObjectName("campaignIdHelp")
    help_text.setWordWrap(True)
    layout.addWidget(help_text)
    return row


def _when_deck_browser_shown(mw: AnkiQt, callback: Callable[[], None]) -> None:
    """Run `callback` once, the next time the deck browser is shown."""
    pending = False

    def on_state(new_state: str, _old_state: str) -> None:
        nonlocal pending
        if new_state == "deckBrowser" and not pending:
            pending = True

            # Removing a hook while Anki runs the hook list skips the next one.
            def run() -> None:
                gui_hooks.state_did_change.remove(on_state)
                callback()

            mw.progress.single_shot(0, run)

    gui_hooks.state_did_change.append(on_state)


class CampaignDialog(QDialog):
    STOP_REMINDERS = 2

    def __init__(self, mw: AnkiQt, body: str, action: str) -> None:
        super().__init__(mw)
        self.mw = mw
        self._fitted_on_show = False
        self.setWindowTitle(tr.qt_misc_campaign_title())
        self.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose)
        self._layout = QVBoxLayout(self)
        self._layout.setContentsMargins(0, 0, 0, 0)
        self._layout.setSpacing(0)
        self.scroll_area = QScrollArea(self)
        self.scroll_area.setWidgetResizable(True)
        self.scroll_area.setFrameShape(QFrame.Shape.NoFrame)
        self.scroll_area.setHorizontalScrollBarPolicy(
            Qt.ScrollBarPolicy.ScrollBarAlwaysOff
        )
        self.scroll_area.setVerticalScrollBarPolicy(
            Qt.ScrollBarPolicy.ScrollBarAsNeeded
        )
        if (viewport := self.scroll_area.viewport()) is not None:
            viewport.setAutoFillBackground(False)
        self._body = QWidget(self.scroll_area)
        self._body.setAutoFillBackground(False)
        self.content = QVBoxLayout(self._body)
        self.instructions = QLabel(body)
        self.instructions.setWordWrap(True)
        self.instructions.setOpenExternalLinks(True)
        self.content.addWidget(self.instructions)
        self.scroll_area.setWidget(self._body)
        self._layout.addWidget(self.scroll_area, 1)
        self._divider = QFrame(self)
        self._divider.setFrameShape(QFrame.Shape.HLine)
        self._divider.setFrameShadow(QFrame.Shadow.Sunken)
        self._divider.hide()
        self._layout.addWidget(self._divider)
        self._footer = QWidget(self)
        self._footer_layout = QVBoxLayout(self._footer)
        self.buttons = QDialogButtonBox(self._footer)
        role = QDialogButtonBox.ButtonRole
        self.proceed = self.buttons.addButton(action, role.AcceptRole)
        stop = self.buttons.addButton(tr.qt_misc_campaign_stop(), role.ActionRole)
        later = self.buttons.addButton(tr.qt_misc_campaign_later(), role.RejectRole)
        later.setDefault(True)
        self._footer_layout.addWidget(self.buttons)
        self._layout.addWidget(self._footer)
        qconnect(self.buttons.accepted, self.accept)
        qconnect(self.buttons.rejected, self.reject)
        qconnect(stop.clicked, lambda: self.done(self.STOP_REMINDERS))

    def _body_height_for_width(self, width: int) -> int:
        if self._body.hasHeightForWidth():
            return max(0, self._body.heightForWidth(width))
        return self._body.sizeHint().height()

    def _available_geometry(self) -> QRect | None:
        screen = self.screen()
        if screen is None and isinstance(self.mw, QWidget):
            screen = self.mw.screen()
        if screen is None:
            screen = QApplication.primaryScreen()
        return screen.availableGeometry() if screen is not None else None

    def fit_to_screen(self, *, center: bool = False) -> None:
        margins = self.content.contentsMargins()
        self._footer_layout.setContentsMargins(
            margins.left(), 12, margins.right(), margins.bottom()
        )
        self.content.invalidate()
        self.content.activate()
        self._footer_layout.invalidate()
        self._footer_layout.activate()

        avail = self._available_geometry()
        if avail is None:
            self.adjustSize()
            return

        style = self.style()
        if (
            self.isVisible()
            and self.frameGeometry().height() > self.geometry().height()
        ):
            frame_w = max(0, self.frameGeometry().width() - self.geometry().width())
            frame_h = max(0, self.frameGeometry().height() - self.geometry().height())
        else:
            frame_w = max(
                0,
                2
                * style.pixelMetric(
                    QStyle.PixelMetric.PM_DefaultFrameWidth, None, self
                ),
            )
            frame_h = max(
                40,
                style.pixelMetric(QStyle.PixelMetric.PM_TitleBarHeight, None, self)
                + 2
                * style.pixelMetric(
                    QStyle.PixelMetric.PM_DefaultFrameWidth, None, self
                ),
            )

        margin = 16
        max_client_w = max(200, avail.width() - frame_w - margin)
        raw_max_h = avail.height() - frame_h
        max_client_h = (
            max(200, raw_max_h - margin) if raw_max_h >= 200 else max(100, raw_max_h)
        )

        if self.minimumWidth() > max_client_w:
            self.setMinimumWidth(max_client_w)
        natural_w = max(
            self.minimumWidth(),
            self._footer.sizeHint().width(),
            # The campaign ID and Copy button share a non-wrapping row.
            self._body.minimumSizeHint().width(),
            min(self._body.sizeHint().width(), 540),
        )
        width = min(natural_w, max_client_w)

        body_h = self._body_height_for_width(width)
        footer_h = self._footer.sizeHint().height()
        needs_scroll = body_h + footer_h > max_client_h
        self._divider.setVisible(needs_scroll)
        if needs_scroll:
            sb_w = self.scroll_area.verticalScrollBar().sizeHint().width()
            width = min(width + sb_w, max_client_w)
            target_h = max_client_h
        else:
            target_h = body_h + footer_h

        # A visible scrollbar can force an extra line of wrapping and keep
        # itself visible. Let Qt lay out the text at full width first.
        if not needs_scroll:
            self.scroll_area.setVerticalScrollBarPolicy(
                Qt.ScrollBarPolicy.ScrollBarAlwaysOff
            )
        self.resize(width, target_h)
        self.scroll_area.setVerticalScrollBarPolicy(
            Qt.ScrollBarPolicy.ScrollBarAsNeeded
        )
        total_w = width + frame_w
        total_h = target_h + frame_h
        if center:
            anchor = (
                self.mw.frameGeometry()
                if isinstance(self.mw, QWidget) and self.mw.isVisible()
                else avail
            )
            x = anchor.x() + (anchor.width() - total_w) // 2
            y = anchor.y() + (anchor.height() - total_h) // 2
        else:
            pos = self.frameGeometry().topLeft()
            x, y = pos.x(), pos.y()
        x = max(avail.left(), min(x, avail.right() - total_w + 1))
        y = max(avail.top(), min(y, avail.bottom() - total_h + 1))
        self.move(x, y)

    def showEvent(self, event: QShowEvent | None) -> None:
        super().showEvent(event)
        if not self._fitted_on_show:
            self._fitted_on_show = True
            self.fit_to_screen(center=True)

    def ask(self) -> bool:
        self.fit_to_screen(center=True)
        profile = self.mw.pm.profile
        result = self.exec()
        if self.mw.pm.profile is not profile:
            return False
        if result == QDialog.DialogCode.Accepted:
            return True
        if result == self.STOP_REMINDERS:
            profile.pop(AUTO_UPLOAD, None)
            profile[REMINDER] = None
        elif profile.get(REMINDER, 0) is not None:
            profile[REMINDER] = int_time() + 86_400
        self.mw.pm.save()
        return False


def _link(url: str, label: str) -> str:
    return f'<a href="{escape(url, quote=True)}">{escape(label)}</a>'


def _invite(mw: AnkiQt, campaign: Campaign) -> None:
    paragraphs = [
        escape(tr.qt_misc_campaign_invitation()),
    ]
    if campaign.totals is not None:
        donors, reviews = campaign.totals
        paragraphs.append(
            escape(
                tr.qt_misc_campaign_status(
                    donors_formatted=QLocale().toString(donors),
                    reviews_formatted=QLocale().toString(reviews),
                )
            )
        )
    paragraphs.append(_link(CAMPAIGN_PAGE, tr.qt_misc_campaign_details()))
    dialog = CampaignDialog(
        mw,
        f"<h2>{escape(tr.qt_misc_campaign_heading())}</h2><p>"
        + "</p><p>".join(paragraphs)
        + "</p>",
        tr.qt_misc_campaign_upload(),
    )
    dialog.setMinimumWidth(540)
    dialog.content.setContentsMargins(22, 18, 22, 16)
    dialog.content.setSpacing(12)

    group = QFrame()
    group.setObjectName("campaignSharing")
    group.setStyleSheet(
        "QFrame#campaignSharing { background: palette(alternate-base); border: 1px solid palette(mid); border-radius: 8px; }"
    )
    details = QVBoxLayout(group)
    details.setContentsMargins(14, 12, 14, 12)
    details.setSpacing(8)
    heading = QLabel(f"<b>{escape(tr.qt_misc_campaign_sharing())}</b>")
    details.addWidget(heading)
    summary = QLabel(tr.qt_misc_campaign_summary())
    summary.setWordWrap(True)
    details.addWidget(summary)
    sharing = QLabel()
    sharing.setObjectName("campaignSharingState")
    sharing.setTextFormat(Qt.TextFormat.PlainText)
    sharing.setWordWrap(True)
    details.addWidget(sharing)

    def show_sharing() -> None:
        sharing.setText(describe_sharing(mw.col, mw.pm.profile))

    def edit_sharing() -> None:
        if SharingDialog(mw, dialog).exec() == QDialog.DialogCode.Accepted:
            show_sharing()

    show_sharing()
    preferences = QPushButton(tr.qt_misc_campaign_preferences())
    details.addWidget(preferences, 0, Qt.AlignmentFlag.AlignLeft)
    qconnect(preferences.clicked, edit_sharing)
    transfer = QToolButton()
    transfer.setText(tr.qt_misc_campaign_transfer())
    transfer.setToolButtonStyle(Qt.ToolButtonStyle.ToolButtonTextBesideIcon)
    transfer.setFocusPolicy(Qt.FocusPolicy.TabFocus)
    transfer.setStyleSheet(
        "QToolButton { background: transparent; border: 1px solid transparent; border-radius: 3px; }"
        "QToolButton:focus { border-color: palette(highlight); }"
    )
    transfer.setArrowType(Qt.ArrowType.RightArrow)
    transfer.setCheckable(True)
    details.addWidget(transfer, 0, Qt.AlignmentFlag.AlignLeft)
    disclosure = QLabel(tr.qt_misc_campaign_consent())
    disclosure.setWordWrap(True)
    disclosure.hide()

    def toggle_transfer(expanded: bool) -> None:
        transfer.setArrowType(
            Qt.ArrowType.DownArrow if expanded else Qt.ArrowType.RightArrow
        )
        disclosure.setVisible(expanded)
        dialog.fit_to_screen()

    qconnect(transfer.toggled, toggle_transfer)
    details.addWidget(disclosure)
    dialog.content.addWidget(group)
    monthly = QCheckBox(tr.qt_misc_campaign_monthly())
    dialog.content.addWidget(monthly)
    help_text = QLabel(tr.qt_misc_campaign_monthly_help())
    help_text.setWordWrap(True)
    help_text.setContentsMargins(22, 0, 0, 0)
    dialog.content.addWidget(help_text)
    automatic = mw.pm.profile.get(AUTO_UPLOAD) is True
    monthly.setChecked(automatic)

    def choose(checked: bool) -> None:
        nonlocal automatic
        automatic = checked

    qconnect(monthly.toggled, choose)
    public = QCheckBox(tr.qt_misc_campaign_public())
    public.setObjectName("campaignPublicSharing")
    dialog.content.addWidget(public)
    public_help = QLabel(tr.qt_misc_campaign_public_help())
    public_help.setWordWrap(True)
    public_help.setContentsMargins(22, 0, 0, 0)
    dialog.content.addWidget(public_help)
    public_sharing = public_sharing_allowed(mw.pm.profile)
    public.setChecked(public_sharing)

    def choose_public(checked: bool) -> None:
        nonlocal public_sharing
        public_sharing = checked

    qconnect(public.toggled, choose_public)
    if (id_row := campaign_id_row(mw.col)) is not None:
        dialog.content.addWidget(id_row)
    if dialog.ask():
        if not automatic:
            mw.pm.profile.pop(AUTO_UPLOAD, None)
            mw.pm.profile.pop(RELAY_CONSENT, None)
        # Stored before the upload, which sends the saved choice.
        set_public_sharing(mw.pm.profile, public_sharing)
        from aqt import donation_transfer

        donation_transfer.prepare(mw, automatic=automatic)
