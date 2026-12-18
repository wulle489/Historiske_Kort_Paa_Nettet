"""Login and cancellable requests inside an isolated Historiske Kort session."""

import base64
import json
import time
import uuid
from pathlib import Path
from urllib.parse import urlsplit

from qgis.PyQt.QtCore import QObject, QTimer, QUrl, QT_VERSION_STR, pyqtSignal
from qgis.PyQt.QtWidgets import QDialog, QHBoxLayout, QLabel, QPushButton, QVBoxLayout, QSizePolicy

from .utils import SITE_ORIGIN, SITE_SEARCH_URL


class LocationPolicyError(RuntimeError):
    """Do not open a login page without an explicit location policy."""


def _block_device_location(page):
    """Install a deny-only policy on this private page, before any navigation."""
    try:
        if hasattr(page, "permissionRequested"):  # Qt WebEngine 6.8+
            from qgis.PyQt.QtWebEngineCore import QWebEnginePermission

            location = QWebEnginePermission.PermissionType.Geolocation

            def deny_location(permission):
                if permission.permissionType() == location:
                    permission.deny()

            page.permissionRequested.connect(deny_location)
            # Pre-deny known origins too, so permission queries already return
            # denied before a page asks to start positioning. Redirects to any
            # other site are covered by the same signal handler above.
            profile = page.profile()
            for origin in (SITE_ORIGIN, "https://auth.dataforsyningen.dk",
                           "https://dataforsyningen.dk"):
                profile.queryPermission(QUrl(origin), location).deny()
        else:  # Qt 5 and Qt 6 before 6.8
            location = getattr(page, "Feature", page).Geolocation
            denied = getattr(page, "PermissionPolicy", page).PermissionDeniedByUser
            set_permission = page.setFeaturePermission

            def deny_feature(origin, feature):
                if feature == location:
                    set_permission(origin, feature, denied)

            page.featurePermissionRequested.connect(deny_feature)
    except (ImportError, AttributeError, RuntimeError, TypeError) as error:
        raise LocationPolicyError("Placering kunne ikke blokeres.") from error


def _browser_classes():
    # Keep search links and previously cached group names usable without WebEngine.
    if QT_VERSION_STR.startswith("6."):
        from qgis.PyQt.QtWebEngineCore import QWebEnginePage, QWebEngineProfile
        from qgis.PyQt.QtWebEngineWidgets import QWebEngineView
    else:
        from qgis.PyQt.QtWebEngineWidgets import (
            QWebEnginePage, QWebEngineProfile, QWebEngineView,
        )
    return QWebEnginePage, QWebEngineProfile, QWebEngineView


def _trusted(url, hostname):
    return (url.scheme() == "https" and url.host() == hostname
            and url.port(443) == 443 and not url.userInfo())


def _on_archive(url):
    return (_trusted(url, urlsplit(SITE_ORIGIN).hostname)
            and url.path().rstrip("/") == "/kort")


def _return_page(url):
    """Only revisit the archive on a known landing page, never during OAuth."""
    path = url.path().rstrip("/")
    if _trusted(url, urlsplit(SITE_ORIGIN).hostname):
        return path == ""
    if _trusted(url, "auth.dataforsyningen.dk"):
        return path in ("", "/manage", "/konto", "/account")
    return (_trusted(url, "dataforsyningen.dk")
            and path in ("", "/konto", "/min-konto", "/account"))


class ArchiveSession(QObject):
    connected = pyqtSignal()
    expired = pyqtSignal()
    message = pyqtSignal(str)

    def __init__(self, parent):
        super().__init__(parent)
        page_class, profile_class, view_class = _browser_classes()
        self.script = Path(__file__).with_name("site.js").read_text(encoding="utf-8")
        self.ready = False
        self.jobs = set()
        self.dialog = QDialog(parent)
        self.dialog.setWindowTitle("Historiske Kort – log ind hos Dataforsyningen")
        self.dialog.resize(970, 770)
        layout = QVBoxLayout(self.dialog)
        actions = QHBoxLayout()
        self.location = QLabel()
        actions.addWidget(self.location, 1)
        self.continue_button = QPushButton("Fortsæt til kortlisten")
        self.continue_button.setAutoDefault(False)
        self.continue_button.clicked.connect(self.resume)
        actions.addWidget(self.continue_button)
        layout.addLayout(actions, 0)
        self.hint = QLabel()
        self.hint.setWordWrap(True)
        policy = getattr(QSizePolicy, "Policy", QSizePolicy)
        self.hint.setSizePolicy(policy.Preferred, policy.Maximum)
        self.location.setSizePolicy(policy.Expanding, policy.Maximum)
        layout.addWidget(self.hint, 0)
        self.view = view_class(self.dialog)
        self.view.setSizePolicy(policy.Expanding, policy.Expanding)
        layout.addWidget(self.view, 1)
        # A profile with no storage name is off the record. Destroy the page
        # before the profile, including when QGIS shuts down with the panel open.
        self.profile = profile_class(self.dialog)
        self.page = page_class(self.profile, self.view)
        try:
            _block_device_location(self.page)
        except LocationPolicyError:
            self.dialog.deleteLater()
            self.deleteLater()
            raise
        self.view.setPage(self.page)
        self.started = False
        self.return_attempted = False
        self.return_timer = QTimer(self)
        self.return_timer.setSingleShot(True)
        self.return_timer.timeout.connect(self._resume_landing)
        self.view.loadStarted.connect(self.return_timer.stop)
        self.view.urlChanged.connect(self._location_changed)
        self.view.loadFinished.connect(self._loaded)
        self.dialog.rejected.connect(self.return_timer.stop)

    def _tell(self, text):
        self.hint.setText(text)
        self.message.emit(text)

    def login(self):
        self.dialog.show()
        self.dialog.raise_()
        self.dialog.activateWindow()
        if not self.started or _return_page(self.page.url()):
            self.return_attempted = False
            self._open_archive()

    def _open_archive(self):
        # Always reuse this very page/profile. Starting a new profile here
        # would discard the login completed on Dataforsyningen's account page.
        self.return_timer.stop()
        self.started = True
        self._tell("Log ind. Hvis du ser din konto, vælg Fortsæt til kortlisten.")
        self.view.load(QUrl(SITE_SEARCH_URL))

    def resume(self, checked=False):
        if not self.ready:
            self.return_attempted = True
            self._open_archive()

    def _resume_landing(self):
        if (not self.started or self.ready or not self.dialog.isVisible()
                or not _return_page(self.page.url())):
            return
        if self.return_attempted:
            self._tell("Du er stadig på kontosiden. Vælg Fortsæt til kortlisten efter login.")
            return
        self.resume()

    def _location_changed(self, url):
        self.return_timer.stop()
        self.location.setText("Adresse: {}://{}".format(url.scheme(), url.host()))
        if self.ready and not _on_archive(url):
            self.invalidate()
        elif self.started and _return_page(url):
            # The account app also changes URLs without a full page load.
            self.return_timer.start(1400)

    def _loaded(self, ok):
        if not self.started or self.ready:
            return
        if not ok:
            # A redirect can cancel the preceding navigation. A later
            # loadFinished(True) must still be able to finish the login.
            self._tell("Indlæsningen blev afbrudt. Vælg Fortsæt til kortlisten for at prøve igen.")
            return
        if _on_archive(self.page.url()):
            self.return_timer.stop()
            self.ready = True
            self.dialog.hide()
            self.connected.emit()
        elif _return_page(self.page.url()):
            self.return_timer.start(700)
        else:
            self._tell("Log ind. Hvis du ser din konto, vælg Fortsæt til kortlisten.")

    def invalidate(self):
        self.return_timer.stop()
        self.started = False
        if self.ready:
            self.ready = False
            self.expired.emit()

    def close(self):
        self.return_timer.stop()
        self.started = self.ready = False
        for job in list(self.jobs):
            job.abort()
        self.dialog.hide()
        self.view.stop()
        self.dialog.deleteLater()
        self.deleteLater()

    def request(self, url, kind):
        if kind != "image":
            base, sep, query = url.partition("?")
            url = base.rstrip("/") + "/__data.json" + sep + query
        job = ArchiveJob(self, url, kind)
        self.jobs.add(job)
        return job


class ArchiveJob(QObject):
    """Pass only selected metadata or bounded image blocks to the Qt main loop."""

    finished = pyqtSignal()
    block = pyqtSignal(bytes)
    progress = pyqtSignal(object, object)

    def __init__(self, session, url, kind):
        super().__init__(session)
        self.session = session
        self.url = url
        self.kind = kind
        self.key = json.dumps(uuid.uuid4().hex)
        self.running = True
        self.received = self.status = 0
        self.error = ""
        self.payload = None
        self.tail = b""
        self.timer = QTimer(self)
        self.timer.setSingleShot(True)
        self.timer.timeout.connect(self._poll)
        self.deadline = time.monotonic() + 120
        QTimer.singleShot(0, self._start)

    def isRunning(self):
        return self.running

    def _run(self, script):
        if not self.running:
            return
        if not self.session.ready or not _on_archive(self.session.page.url()):
            self._finish("Log ind på Historiske Kort igen.", 401)
            return
        # ApplicationWorld = 1 in both Qt 5 and Qt 6.
        self.session.page.runJavaScript(script, 1, self._response)

    def _start(self):
        self._run("{}({}, {}, {})".format(
            self.session.script, self.key, json.dumps(self.url), json.dumps(self.kind)
        ))

    def _poll(self):
        self._run("""(() => {
            const jobs = globalThis.hkJobs;
            const job = jobs && jobs.get(%s);
            if (!job) return {error: "Sessionen er lukket. Log ind igen.", status: 401};
            if (!job.result) return {waiting: true};
            const data = job.result;
            job.result = null;
            if (data.chunk !== undefined && !data.done) job.more();
            else jobs.delete(%s);
            return data;
        })()""" % (self.key, self.key))

    def _response(self, value):
        if not self.running:
            return
        if not isinstance(value, dict):
            self._finish("Intet svar fra arkivet. Log ind igen.", 401)
        elif value.get("error"):
            self._finish(value["error"], int(value.get("status", 0)))
        elif value.get("started") or value.get("waiting"):
            if time.monotonic() > self.deadline:
                self.abort("Tiden udløb. Prøv igen.")
            else:
                self.timer.start(15 if self.received else 60)
        elif "json" in value:
            try:
                self.payload = json.loads(value["json"])
            except (TypeError, ValueError):
                self._finish("Ukendt svarformat fra Historiske Kort.")
                return
            self._finish("", 200)
        elif "chunk" in value and self.kind == "image":
            try:
                raw = base64.b64decode(value["chunk"], validate=True)
            except ValueError:
                self.abort("Ugyldigt billedsvar.")
                return
            if not self.received and not raw.startswith(b"\xff\xd8\xff"):
                self.abort("Svaret er ikke en JPEG-skanning. Åbn kortet på hjemmesiden.")
                return
            self.deadline = time.monotonic() + 120
            self.received += len(raw)
            self.tail = (self.tail + raw)[-4096:]
            self.block.emit(raw)
            self.progress.emit(self.received, int(value.get("total", 0)))
            if value.get("done"):
                if b"\xff\xd9" not in self.tail:
                    self._finish("Skanningen blev afbrudt. Prøv igen.")
                else:
                    self._finish("", 200)
            elif self.running:
                self.timer.start(0)
        else:
            self.abort("Ukendt svar fra Historiske Kort.")

    def _finish(self, error, status=0):
        if not self.running:
            return
        self.running = False
        self.timer.stop()
        self.session.jobs.discard(self)
        self.error = error
        self.status = status
        if status == 401:
            self.session.invalidate()
        self.finished.emit()
        self.deleteLater()

    def abort(self, message="Annulleret"):
        if not self.running:
            return
        if _on_archive(self.session.page.url()):
            self.session.page.runJavaScript("""(() => {
                const jobs = globalThis.hkJobs;
                const j = jobs && jobs.get(%s);
                if (j) { j.ctrl.abort(); jobs.delete(%s); }
            })()""" % (self.key, self.key), 1)
        self._finish(message)
