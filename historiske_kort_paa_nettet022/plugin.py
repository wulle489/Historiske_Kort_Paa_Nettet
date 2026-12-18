"""A minimal dock for the authenticated Historiske Kort SvelteKit archive.

Reuses the original plugin's hardened private browser session and on-disk
JPEG preview decoder, not its large user-interface implementation.
"""
import os
import uuid
from urllib.parse import urlparse

from qgis.PyQt.QtCore import QIODevice, QSaveFile, QTemporaryDir, Qt
from qgis.PyQt.QtGui import QDesktopServices, QIcon, QImageReader
from qgis.PyQt.QtCore import QUrl
from qgis.PyQt.QtWidgets import (
    QApplication, QComboBox, QDockWidget, QFileDialog, QFormLayout,
    QGridLayout, QHBoxLayout, QLabel, QLineEdit, QMessageBox, QPushButton,
    QSpinBox, QSplitter, QTableWidget, QTableWidgetItem, QVBoxLayout, QWidget,
    QAbstractItemView, QHeaderView,
)
try:
    from qgis.PyQt.QtGui import QAction
except ImportError:
    from qgis.PyQt.QtWidgets import QAction
from qgis.core import (
    QgsCoordinateReferenceSystem, QgsCoordinateTransform, QgsCsException,
    QgsGeometry, QgsPointXY, QgsProject, QgsRasterLayer, QgsSettings,
)
from qgis.gui import QgsMapToolEmitPoint

from .website import ArchiveSession, LocationPolicyError
from .iiif_view import IiifTileView
from .search import matches
from .utils import (
    DOWNLOAD_BASE, SITE_SEARCH_URL, build_site_search_url, display_text,
    format_point_wkt, format_polygon_wkt, media_url, period_text, record_url,
    widths_for,
)


def enum(owner, section, name):
    scoped = getattr(owner, section, None)
    if scoped is not None and hasattr(scoped, name):
        return getattr(scoped, name)
    return getattr(owner, name)


RIGHT_DOCK = enum(Qt, "DockWidgetArea", "RightDockWidgetArea")
ROLE = enum(Qt, "ItemDataRole", "UserRole")
SELECT_ROWS = enum(QAbstractItemView, "SelectionBehavior", "SelectRows")
SINGLE_SELECT = enum(QAbstractItemView, "SelectionMode", "SingleSelection")
NO_EDIT = enum(QAbstractItemView, "EditTrigger", "NoEditTriggers")
WRITE_ONLY = enum(QIODevice, "OpenModeFlag", "WriteOnly")
PAGE_SIZE = 50
FILTER_LIMIT = 5000
SETTINGS_FOLDER = "HistoriskeKortPaaNettet/download_folder"
SETTINGS_PREVIEW = "HistoriskeKortPaaNettet/preview_size"
WGS84 = QgsCoordinateReferenceSystem("EPSG:4326")
PREVIEW_LAYER_PROPERTY = "historiske_kort_paa_nettet/temporary_preview"
RESULT_GROUP_NAME = "Historiske kort på nettet"


def button(caption, callback, tooltip=""):
    b = QPushButton(caption)
    b.clicked.connect(callback)
    if tooltip:
        b.setToolTip(tooltip)
    return b


class HistoriskeKortPaaNettet:
    def __init__(self, iface):
        self.iface = iface
        self.canvas = iface.mapCanvas()
        self.session = None
        self.active_job = None
        self.image_job = None
        self.image_file = None
        self.image_path = ""
        self.image_mode = ""
        self.image_media = None
        self.current_record = None
        self.scans = []
        self.scan_index = 0
        self.records = []
        self.all_filtered = None
        self.archive_total = 0
        self.offset = 0
        self.query = {}
        self.filters = {}
        self.area_wkt = ""
        self.area_description = "Alle områder"
        self.group_data = []
        self.point_tool = None
        self.previous_tool = None
        self.tmp = QTemporaryDir()
        self.unloading = False
        self.action = None
        self.dock = None

    def initGui(self):
        icon = QIcon(os.path.join(os.path.dirname(__file__), "icon.png"))
        self.action = QAction(icon, "Historiske Kort På Nettet", self.iface.mainWindow())
        self.action.triggered.connect(self.show)
        self.iface.addPluginToMenu("&Web", self.action)
        self.iface.addToolBarIcon(self.action)
        self._ui()

    def _ui(self):
        self.dock = QDockWidget("Historiske Kort På Nettet", self.iface.mainWindow())
        self.dock.setObjectName("HistoriskeKortPaaNettetDock")
        root = QWidget()
        self.dock.setWidget(root)
        main = QVBoxLayout(root)
        main.setContentsMargins(8, 8, 8, 8)
        main.setSpacing(6)

        connection = QHBoxLayout()
        self.login_button = button("Log ind", self.login)
        connection.addWidget(self.login_button)
        self.logout_button = button("Afbryd", self.logout)
        self.logout_button.setEnabled(False)
        connection.addWidget(self.logout_button)
        self.connection_status = QLabel("Ikke forbundet")
        connection.addWidget(self.connection_status, 1)
        main.addLayout(connection)

        location = QHBoxLayout()
        self.point_button = button("Klik i kortet", self.use_point)
        location.addWidget(self.point_button)
        location.addWidget(button("Synligt udsnit", self.use_extent))
        location.addWidget(button("Alle områder", self.clear_area))
        main.addLayout(location)
        self.area_status = QLabel(self.area_description)
        main.addWidget(self.area_status)

        filters = QGridLayout()
        self.groups = QComboBox()
        self.groups.addItem("Alle kortgrupper", "")
        self.groups.currentIndexChanged.connect(self._groups_changed)
        self.series = QComboBox()
        self.series.addItem("Alle kortværker", "")
        filters.addWidget(QLabel("Kortgruppe"), 0, 0)
        filters.addWidget(self.groups, 0, 1, 1, 3)
        filters.addWidget(QLabel("Kortværk"), 1, 0)
        filters.addWidget(self.series, 1, 1, 1, 3)

        self.year_from = QSpinBox()
        self.year_from.setRange(0, 2100)
        self.year_from.setSpecialValueText("Alle")
        self.year_to = QSpinBox()
        self.year_to.setRange(0, 2100)
        self.year_to.setSpecialValueText("Alle")
        self.scale = QSpinBox()
        self.scale.setRange(0, 10000000)
        self.scale.setSpecialValueText("Alle")
        self.scale.setSingleStep(1000)
        self.scale.setToolTip("Målestoksnævner for præcis 1:n (fx 4000)")
        filters.addWidget(QLabel("Fra år"), 2, 0)
        filters.addWidget(self.year_from, 2, 1)
        filters.addWidget(QLabel("Til år"), 2, 2)
        filters.addWidget(self.year_to, 2, 3)
        filters.addWidget(QLabel("1:"), 3, 0)
        filters.addWidget(self.scale, 3, 1)
        filters.addWidget(QLabel("(præcis målestok)"), 3, 2, 1, 2)
        main.addLayout(filters)

        query_row = QHBoxLayout()
        self.text = QLineEdit()
        self.text.setPlaceholderText("Søg titel, stednavn eller kortværk …")
        self.text.returnPressed.connect(self.search)
        query_row.addWidget(self.text, 1)
        self.search_button = button("Søg", self.search)
        query_row.addWidget(self.search_button)
        main.addLayout(query_row)

        self.status = QLabel("Vælg søgekriterier, og log ind.")
        self.status.setWordWrap(True)
        main.addWidget(self.status)

        splitter = QSplitter(enum(Qt, "Orientation", "Vertical"))
        main.addWidget(splitter, 1)

        result_wrap = QWidget()
        result_layout = QVBoxLayout(result_wrap)
        result_layout.setContentsMargins(0, 0, 0, 0)
        self.table = QTableWidget(0, 5)
        self.table.setHorizontalHeaderLabels(["Titel", "Kortgruppe", "Kortværk", "Gældende", "Målestok"])
        self.table.setSelectionBehavior(SELECT_ROWS)
        self.table.setSelectionMode(SINGLE_SELECT)
        self.table.setEditTriggers(NO_EDIT)
        self.table.setAlternatingRowColors(True)
        self.table.verticalHeader().hide()
        self.table.horizontalHeader().setStretchLastSection(False)
        self.table.horizontalHeader().setSectionResizeMode(enum(QHeaderView, "ResizeMode", "Interactive"))
        for c, width in ((0, 180), (1, 110), (2, 150), (3, 85), (4, 85)):
            self.table.setColumnWidth(c, width)
        self.table.itemSelectionChanged.connect(self.select_record)
        result_layout.addWidget(self.table, 1)
        pager = QHBoxLayout()
        self.prev_page = button("◀ Forrige side", self.previous_page)
        self.next_page = button("Næste side ▶", self.next_page)
        self.page_status = QLabel("0 resultater")
        pager.addWidget(self.prev_page)
        pager.addWidget(self.page_status, 1)
        pager.addWidget(self.next_page)
        result_layout.addLayout(pager)
        splitter.addWidget(result_wrap)

        preview_wrap = QWidget()
        preview_layout = QVBoxLayout(preview_wrap)
        preview_layout.setContentsMargins(0, 0, 0, 0)
        upper = QHBoxLayout()
        upper.addWidget(QLabel("Preview"))
        upper.addStretch(1)
        self.prev_scan = button("◀", self._previous_scan)
        self.scan_label = QLabel("0/0")
        self.next_scan = button("▶", self._next_scan)
        upper.addWidget(self.prev_scan)
        upper.addWidget(self.scan_label)
        upper.addWidget(self.next_scan)
        preview_layout.addLayout(upper)
        self.preview = IiifTileView()
        self.preview.setMinimumHeight(190)
        preview_layout.addWidget(self.preview, 1)
        zoom = QHBoxLayout()
        zoom.addWidget(button("Tilpas", self.preview.fitPreview))
        zoom.addWidget(button("+", lambda: self.preview.zoomBy(1.3)))
        zoom.addWidget(button("−", lambda: self.preview.zoomBy(1 / 1.3)))
        zoom.addWidget(QLabel("Preview"))
        self.preview_size = QComboBox()
        for n in (1000, 2000, 3000):
            self.preview_size.addItem(f"{n:,} px".replace(",", "."), n)
        saved = QgsSettings().value(SETTINGS_PREVIEW, 2000, type=int)
        self.preview_size.setCurrentIndex(max(0, self.preview_size.findData(saved)))
        self.preview_size.currentIndexChanged.connect(self.refresh_preview)
        zoom.addWidget(self.preview_size)
        preview_layout.addLayout(zoom)
        download_options = QHBoxLayout()
        download_options.addWidget(QLabel("Downloadstørrelse"))
        self.download_size = QComboBox()
        for label, value in (("1.000 px", 1000), ("2.000 px", 2000),
                             ("4.000 px", 4000), ("8.000 px", 8000),
                             ("12.000 px", 12000), ("JPEG i fuld opløsning", "original")):
            self.download_size.addItem(label, value)
        self.download_size.setCurrentIndex(2)
        download_options.addWidget(self.download_size, 1)
        preview_layout.addLayout(download_options)
        actions = QHBoxLayout()
        self.download_button = button("Download", self.download)
        self.temp_layer_button = button("Georeferér", self.show_temp_layer, "Vis valgt skanning som midlertidigt lag med omtrentlig placering")
        self.clear_temp_button = button("Ryd midlertidige lag", self.clear_temp_layers)
        self.web_button = button("Åbn på web", self.open_web)
        actions.addWidget(self.download_button)
        actions.addWidget(self.temp_layer_button)
        actions.addWidget(self.clear_temp_button)
        actions.addWidget(self.web_button)
        preview_layout.addLayout(actions)
        self.preview_status = QLabel("Markér et kort for at se et preview.")
        self.preview_status.setWordWrap(True)
        preview_layout.addWidget(self.preview_status)
        splitter.addWidget(preview_wrap)
        splitter.setSizes([350, 370])

        self.dock.resize(600, 800)
        self.iface.addDockWidget(RIGHT_DOCK, self.dock)
        self.dock.hide()
        self._refresh_buttons()

    def show(self, checked=False):
        if self.dock:
            self.dock.show()
            self.dock.raise_()

    def _info(self, msg):
        self.status.setText(msg)

    def _connected(self):
        return self.session is not None and self.session.ready

    def _refresh_buttons(self):
        connected = self._connected()
        self.login_button.setEnabled(not connected)
        self.logout_button.setEnabled(self.session is not None)
        self.search_button.setEnabled(connected and self.active_job is None)
        selected = self.current_record is not None
        available = selected and bool(self.scans) and connected and self.image_job is None
        self.download_button.setEnabled(available)
        self.temp_layer_button.setEnabled(available)
        self.clear_temp_button.setEnabled(self._has_temp_layers())
        self.web_button.setEnabled(selected)
        self.prev_scan.setEnabled(available and self.scan_index > 0)
        self.next_scan.setEnabled(available and self.scan_index + 1 < len(self.scans))
        self.prev_page.setEnabled(self.active_job is None and self.offset > 0)
        limit = len(self.all_filtered) if self.all_filtered is not None else self.archive_total
        self.next_page.setEnabled(self.active_job is None and self.offset + PAGE_SIZE < limit)
        multiple_pages = limit > PAGE_SIZE
        self.prev_page.setVisible(multiple_pages)
        self.next_page.setVisible(multiple_pages)

    def login(self, checked=False):
        if self.session is None:
            try:
                self.session = ArchiveSession(self.dock)
            except LocationPolicyError:
                self._info("Login blev blokeret: geolokation kunne ikke afvises sikkert.")
                return
            except (ImportError, OSError, RuntimeError) as error:
                self._info("Qt WebEngine mangler i QGIS. Installér den passende Qt WebEngine-pakke.")
                return
            self.session.connected.connect(self._logged_in)
            self.session.expired.connect(self._expired)
            self.session.message.connect(self.connection_status.setText)
        self.connection_status.setText("Åbn loginvindue …")
        self.session.login()
        self._refresh_buttons()

    def _logged_in(self):
        self.connection_status.setText("Forbundet")
        self._info("Forbundet til Historiske Kort På Nettet. Søger kortgrupper …")
        self._load_groups()
        self._refresh_buttons()

    def _expired(self):
        self.connection_status.setText("Session udløbet – log ind igen")
        self._info("Forbindelsen er udløbet. Tryk Log ind.")
        self._refresh_buttons()

    def logout(self, checked=False):
        self._cancel_active()
        self._cancel_image()
        if self.session is not None:
            self.session.close()
            self.session = None
        self.connection_status.setText("Ikke forbundet")
        self._info("Forbindelsen er afbrudt.")
        self._refresh_buttons()

    def _request(self, url, kind, callback):
        self._cancel_active()
        job = self.session.request(url, kind)
        self.active_job = job
        self._refresh_buttons()

        def complete():
            if self.unloading or self.active_job is not job:
                return
            self.active_job = None
            self._refresh_buttons()
            if job.error:
                self._info(job.error)
                if kind == "detail":
                    self.preview.showMessage("Kunne ikke hente kortets detaljer.")
                return
            callback(job.payload or {})
        job.finished.connect(complete)

    def _cancel_active(self):
        job = self.active_job
        self.active_job = None
        if job is not None and job.isRunning():
            job.abort()

    def _load_groups(self):
        if not self._connected():
            return
        self._request(SITE_SEARCH_URL, "groups", self._groups_loaded)

    def _groups_loaded(self, payload):
        raw = payload.get("groups") or payload.get("cards") or []
        groups = []
        for item in raw:
            if not isinstance(item, dict):
                continue
            name = display_text(item.get("kortgruppe"))
            if not name:
                continue
            values = item.get("kortvaerker") or []
            if not isinstance(values, list):
                values = []
            groups.append((name, sorted({display_text(x) for x in values if display_text(x)})))
        unique = {name: works for name, works in groups}
        self.group_data = sorted(unique.items(), key=lambda row: row[0].casefold())
        self.groups.blockSignals(True)
        self.groups.clear()
        self.groups.addItem("Alle kortgrupper", "")
        for name, works in self.group_data:
            self.groups.addItem(name, name)
        self.groups.blockSignals(False)
        self._groups_changed()
        self._info("{} kortgrupper indlæst. Klar til søgning.".format(len(self.group_data)))

    def _groups_changed(self, *_):
        chosen = self.groups.currentData() or ""
        values = sorted({work for name, works in self.group_data
                         if not chosen or chosen == name for work in works}, key=str.casefold)
        self.series.clear()
        self.series.addItem("Alle kortværker", "")
        for value in values:
            self.series.addItem(value, value)

    def use_point(self, checked=False):
        if self.point_tool is None:
            self.point_tool = QgsMapToolEmitPoint(self.canvas)
            self.point_tool.canvasClicked.connect(self._point_clicked)
        self.previous_tool = self.canvas.mapTool()
        self.canvas.setMapTool(self.point_tool)
        self.area_status.setText("Klik på et punkt i QGIS-kortet …")

    def _to_wgs84(self, point):
        src = self.canvas.mapSettings().destinationCrs()
        return QgsCoordinateTransform(src, WGS84, QgsProject.instance()).transform(point)

    def _point_clicked(self, point, mouse_button=None):
        try:
            p = self._to_wgs84(point)
            self.area_wkt = format_point_wkt(p.x(), p.y())
            self.area_description = "Punkt: {:.5f}, {:.5f}".format(p.x(), p.y())
            self.area_status.setText(self.area_description)
        except (QgsCsException, ValueError) as error:
            self._info("Kunne ikke transformere koordinater: {}".format(error))
        finally:
            if self.previous_tool is not None and self.previous_tool is not self.point_tool:
                self.canvas.setMapTool(self.previous_tool)
                self.previous_tool = None

    def use_extent(self, checked=False):
        r = self.canvas.extent()
        if r.isEmpty():
            self._info("QGIS-kortet har ikke et gyldigt udsnit.")
            return
        pts = [QgsPointXY(r.xMinimum(), r.yMinimum()),
               QgsPointXY(r.xMaximum(), r.yMinimum()),
               QgsPointXY(r.xMaximum(), r.yMaximum()),
               QgsPointXY(r.xMinimum(), r.yMaximum())]
        try:
            coords = [self._to_wgs84(p) for p in pts]
            self.area_wkt = format_polygon_wkt([(p.x(), p.y()) for p in coords])
            self.area_description = "Aktuelt QGIS-kortudsnit"
            self.area_status.setText(self.area_description)
        except (QgsCsException, ValueError) as error:
            self._info("Ugyldigt kortudsnit: {}".format(error))

    def clear_area(self, checked=False):
        self.area_wkt = ""
        self.area_description = "Alle områder"
        self.area_status.setText(self.area_description)

    def _make_query(self):
        params = {"sort": "gaeldendeperiode_gaeldendefra", "direction": "asc"}
        if self.area_wkt:
            params["geometri"] = self.area_wkt
        if self.text.text().strip():
            params["fritekstsoegning"] = self.text.text().strip()
        if self.groups.currentData():
            params["kortgruppe"] = [self.groups.currentData()]
        if self.series.currentData():
            params["kortvaerk"] = [self.series.currentData()]
        return params

    def search(self, checked=False):
        if not self._connected():
            self._info("Log ind på Historiske Kort først.")
            return
        start, end = self.year_from.value(), self.year_to.value()
        if start and end and start > end:
            self._info("Fra år må ikke være større end Til år.")
            return
        self._cancel_active()
        self._cancel_image()
        self.current_record = None
        self.scans = []
        self.preview.showMessage("Vælg et søgeresultat …")
        self.query = self._make_query()
        self.filters = {"from": start, "to": end, "scale": self.scale.value(), "mode": "exact"}
        self.all_filtered = [] if start or end or self.scale.value() else None
        self.archive_total = 0
        self.offset = 0
        self.records = []
        self.collect_offset = 0
        self.seen_ids = set()
        self.table.setRowCount(0)
        self._fetch_page()

    def _fetch_page(self):
        at = self.collect_offset if self.all_filtered is not None else self.offset
        params = dict(self.query, limit=PAGE_SIZE, offset=at)
        self._info("Henter kort {} …".format(at + 1))
        self._request(build_site_search_url(params), "search", self._page_loaded)

    def _page_loaded(self, payload):
        results = payload.get("results") or {}
        items = results.get("items") if isinstance(results, dict) else None
        if not isinstance(items, list):
            self._info("Uventet resultatformat fra Historiske Kort.")
            return
        records = [self._record(it) for it in items if isinstance(it, dict)]
        try:
            total = int(results.get("total", len(records)))
        except (TypeError, ValueError):
            total = len(records)
        self.archive_total = total
        if self.all_filtered is not None:
            for record in records:
                key = record.get("id")
                if key and key in self.seen_ids:
                    continue
                if key:
                    self.seen_ids.add(key)
                if matches(record, self.filters):
                    self.all_filtered.append(record)
            self.collect_offset += len(items)
            if self.collect_offset < total and self.collect_offset < FILTER_LIMIT and items:
                self._info("Gennemgår {} af {} kort; {} matcher …".format(
                    self.collect_offset, total, len(self.all_filtered)))
                self._fetch_page()
                return
            self.records = self.all_filtered[:PAGE_SIZE]
            self._render_results()
            if self.collect_offset < total:
                self._info("Kun første {} af {} kort gennemgået. Afgræns søgningen for et fuldstændigt resultat.".format(self.collect_offset, total))
            else:
                self._info("{} kort matcher filtrene (af {}).".format(len(self.all_filtered), total))
            return
        self.records = records
        self._render_results()
        self._info("{} kort i arkivet; viser {}–{}.".format(
            total, self.offset + 1 if records else 0, self.offset + len(records)))

    @staticmethod
    def _record(item, previous=None):
        record = dict(previous or {})
        raw = item.get("record") if isinstance(item.get("record"), dict) else item
        record.update({k: v for k, v in raw.items() if v is not None})
        record["id"] = display_text(item.get("id") or record.get("id"))
        record["titel"] = record.get("titel") or item.get("title") or "(uden titel)"
        record["notice"] = item.get("notice") or record.get("notice")
        record["files"] = item.get("files") or record.get("medier") or []
        return record

    def _render_results(self):
        self.table.blockSignals(True)
        self.table.setRowCount(0)
        for record in self.records:
            i = self.table.rowCount()
            self.table.insertRow(i)
            values = [display_text(record.get("titel")), display_text(record.get("kortgruppe")),
                      display_text(record.get("kortvaerk")), period_text(record),
                      display_text(record.get("maalestok"))]
            for c, value in enumerate(values):
                cell = QTableWidgetItem(value)
                if c == 0:
                    cell.setData(ROLE, record)
                self.table.setItem(i, c, cell)
        self.table.blockSignals(False)
        total = len(self.all_filtered) if self.all_filtered is not None else self.archive_total
        if total:
            self.page_status.setText("Viser {}–{} af {}".format(self.offset + 1,
                self.offset + len(self.records), total))
        else:
            self.page_status.setText("0 resultater")
        self._refresh_buttons()

    def previous_page(self, checked=False):
        if self.offset < PAGE_SIZE:
            return
        self.offset -= PAGE_SIZE
        self._change_page()

    def next_page(self, checked=False):
        count = len(self.all_filtered) if self.all_filtered is not None else self.archive_total
        if self.offset + PAGE_SIZE >= count:
            return
        self.offset += PAGE_SIZE
        self._change_page()

    def _change_page(self):
        self._cancel_active()
        self._cancel_image()
        self.current_record = None
        self.scans = []
        self.preview.showMessage("Vælg et søgeresultat …")
        if self.all_filtered is not None:
            self.records = self.all_filtered[self.offset:self.offset + PAGE_SIZE]
            self._render_results()
        else:
            self._fetch_page()

    def select_record(self):
        selected = self.table.selectedItems()
        if not selected:
            return
        record = self.table.item(selected[0].row(), 0).data(ROLE)
        if not isinstance(record, dict):
            return
        self._cancel_image()
        self.current_record = record
        self.scans = []
        self.preview.showMessage("Henter kortoplysninger …")
        self.preview_status.setText(display_text(record.get("titel")))
        self._refresh_buttons()
        identifier = record.get("id", "")
        if not identifier or not record_url(identifier):
            self.preview.showMessage("Kortet har ikke en gyldig ID. Åbn på web.")
            return
        self._request(record_url(identifier), "detail", lambda result: self._detail_loaded(record, result))

    def _detail_loaded(self, record, payload):
        item = payload.get("item")
        if not isinstance(item, dict) or display_text(item.get("id")) != record.get("id"):
            self.preview.showMessage("Kunne ikke læse kortets detaljer. Åbn det på web.")
            return
        self.current_record = self._record(item, record)
        self.scans = []
        rights = display_text(self.current_record.get("notice")) in ("seacharts", "seacharts-faroes")
        rights = rights or "søkort" in display_text(self.current_record.get("kortgruppe")).casefold()
        if rights:
            self.preview.showMessage("Kortet kræver accept af rettigheder på hjemmesiden.")
            self._refresh_buttons()
            return
        raw = item.get("files") or self.current_record.get("medier") or []
        if isinstance(raw, list):
            for media in raw:
                url = media_url(media)
                if url and all(u != url for u, _ in self.scans):
                    self.scans.append((url, media))
        self.scan_index = 0
        self._scan_changed()

    def _scan_changed(self):
        self.scan_label.setText("{}/{}".format(
            self.scan_index + 1 if self.scans else 0, len(self.scans)))
        self._refresh_buttons()
        if self.scans:
            self.refresh_preview()
        else:
            self.preview.showMessage("Ingen direkte skanning tilgængelig. Åbn kortet på web.")

    def _previous_scan(self, checked=False):
        if self.scan_index > 0:
            self.scan_index -= 1
            self._scan_changed()

    def _next_scan(self, checked=False):
        if self.scan_index + 1 < len(self.scans):
            self.scan_index += 1
            self._scan_changed()

    @staticmethod
    def _size_variant(url, media, desired):
        if not url.startswith(DOWNLOAD_BASE) or not isinstance(media, dict):
            return ""
        try:
            actual = int(media.get("width") or 0)
        except (TypeError, ValueError):
            actual = 0
        if desired == "original":
            if media.get("jpeg"):
                variant = "jpeg"
            elif url.lower().endswith((".jpg", ".jpeg")):
                variant = "original"
            else:
                return ""
        elif actual and actual <= desired:
            # Keep original resolution when no smaller preset exists.
            if media.get("jpeg"):
                variant = "jpeg"
            elif url.lower().endswith((".jpg", ".jpeg")):
                variant = "original"
            else:
                variant = str(min(1000, desired))
        else:
            choices = widths_for(actual) if actual else []
            variant = str(max((n for n in choices if n <= desired), default=1000))
        return url + "?storrelse=" + variant

    def refresh_preview(self, checked=False):
        if not self.scans or not self._connected():
            return
        url, media = self.scans[self.scan_index]
        size = self.preview_size.currentData() or 2000
        QgsSettings().setValue(SETTINGS_PREVIEW, size)
        endpoint = self._size_variant(url, media, size)
        if not endpoint:
            self.preview.showMessage("JPEG-preview er ikke tilgængeligt. Åbn på web.")
            return
        self._save_image(endpoint, "preview", None, url, media)

    def _cancel_image(self):
        job = self.image_job
        self.image_job = None
        if job is not None and job.isRunning():
            job.abort()
        if self.image_file is not None:
            try:
                self.image_file.cancelWriting()
            except RuntimeError:
                pass
        self.image_file = None
        self.image_mode = ""
        self._refresh_buttons()

    def _save_image(self, endpoint, mode, destination, url, media):
        if not self._connected():
            return
        self._cancel_image()
        if mode == "preview":
            if not self.tmp.isValid():
                self.preview.showMessage("Kunne ikke oprette midlertidigt preview.")
                return
            destination = os.path.join(self.tmp.path(), uuid.uuid4().hex + ".jpg")
            self.preview.showMessage("Henter preview …")
        f = QSaveFile(destination)
        if not f.open(WRITE_ONLY):
            self.preview_status.setText("Kunne ikke skrive: " + f.errorString())
            return
        job = self.session.request(endpoint, "image")
        self.image_job = job
        self.image_file = f
        self.image_path = destination
        self.image_mode = mode
        self.image_media = media
        self.preview_status.setText("Henter skanning …")
        self._refresh_buttons()

        def write_block(data):
            if self.image_job is job and f.write(data) != len(data):
                job.abort("Diskfejl: " + f.errorString())

        def complete():
            if self.unloading or self.image_job is not job:
                return
            self.image_job = None
            self.image_file = None
            self.image_mode = ""
            if job.error:
                f.cancelWriting()
                self.preview_status.setText(job.error)
                if mode == "preview":
                    self.preview.showMessage(job.error)
                self._refresh_buttons()
                return
            if not f.commit():
                self.preview_status.setText(f.errorString())
                self._refresh_buttons()
                return
            if mode == "preview":
                reader = QImageReader(destination)
                dimensions = reader.size()
                if dimensions.isValid() and not dimensions.isEmpty():
                    self.preview.loadLocal(destination, url, dimensions, media)
                    self.preview_status.setText("{} × {} px".format(dimensions.width(), dimensions.height()))
                else:
                    self.preview.showMessage("JPEG-skanningen kunne ikke åbnes.")
            elif mode == "temp_layer":
                self._add_temp_layer(destination)
            else:
                QgsSettings().setValue(SETTINGS_FOLDER, os.path.dirname(destination))
                self.preview_status.setText("Gemt: " + destination)
                self._info("Skanningen er gemt som {}.".format(destination))
            self._refresh_buttons()

        job.block.connect(write_block)
        job.finished.connect(complete)

    def _download(self):
        if not self.scans or not self._connected() or self.image_job is not None:
            return
        url, media = self.scans[self.scan_index]
        title = display_text(self.current_record.get("titel"), "historisk_kort")
        import re
        title = re.sub(r"[^\w. -]", "_", title, flags=re.UNICODE).strip(". ")[:90] or "kort"
        root = QgsSettings().value(SETTINGS_FOLDER, os.path.expanduser("~"), type=str)
        dest, _ = QFileDialog.getSaveFileName(
            self.dock, "Gem kortskanning", os.path.join(root, title + ".jpg"), "JPEG (*.jpg)")
        if not dest:
            return
        if not dest.lower().endswith((".jpg", ".jpeg")):
            dest += ".jpg"
        endpoint = self._size_variant(url, media, self.download_size.currentData())
        if not endpoint:
            self._info("Denne skanning kan ikke leveres som JPEG. Brug hjemmesiden.")
            return
        self._save_image(endpoint, "download", dest, url, media)

    def download(self, checked=False):
        self._download()

    @staticmethod
    def _normalized_wkt(value):
        wkt = display_text(value)
        if wkt.upper().startswith("SRID=") and ";" in wkt:
            return wkt.split(";", 1)[1].lstrip()
        return wkt

    def _has_area_geometry(self, record):
        wkt = self._normalized_wkt(record.get("geometri"))
        if not wkt.upper().lstrip().startswith(("POLYGON", "MULTIPOLYGON")):
            return False
        geometry = QgsGeometry.fromWkt(wkt)
        if geometry.isNull() or geometry.isEmpty():
            return False
        bounds = geometry.boundingBox()
        return bounds.width() > 0 and bounds.height() > 0

    def show_temp_layer(self, checked=False):
        if not self.scans or not self._connected() or self.image_job is not None:
            return
        record = self.current_record or {}
        if not self._has_area_geometry(record):
            self._info("Kortet har ikke et brugbart dækningsområde til omtrentlig placering.")
            return
        if not self.tmp or not self.tmp.isValid():
            self._info("QGIS kunne ikke oprette en midlertidig mappe.")
            return
        url, media = self.scans[self.scan_index]
        title = display_text(record.get("titel"), "historisk_kort")
        import re
        title = re.sub(r"[^\w. -]", "_", title, flags=re.UNICODE).strip(". ")[:90] or "kort"
        destination = os.path.join(self.tmp.path(), title + "_temp_" + uuid.uuid4().hex[:8] + ".jpg")
        size = self.preview_size.currentData() or 2000
        endpoint = self._size_variant(url, media, size)
        if not endpoint:
            self._info("Denne skanning kan ikke leveres som JPEG. Brug hjemmesiden.")
            return
        self._save_image(endpoint, "temp_layer", destination, url, media)

    def _image_dimensions(self, image_path):
        reader = QImageReader(image_path)
        size = reader.size()
        if size.isValid() and size.width() > 0 and size.height() > 0:
            return size.width(), size.height()
        image = reader.read()
        if image.isNull() or image.width() <= 0 or image.height() <= 0:
            raise RuntimeError("JPEG-filens størrelse kunne ikke læses")
        return image.width(), image.height()

    def _write_world_file(self, image_path, bounds, width, height):
        if width <= 0 or height <= 0:
            raise RuntimeError("JPEG-filen har ugyldige dimensioner")
        pixel_width = bounds.width() / float(width)
        pixel_height = bounds.height() / float(height)
        values = (
            pixel_width,
            0.0,
            0.0,
            -pixel_height,
            bounds.xMinimum() + pixel_width / 2.0,
            bounds.yMaximum() - pixel_height / 2.0,
        )
        payload = ("\n".join("{:.15g}".format(value) for value in values) + "\n").encode("ascii")
        world_path = os.path.splitext(image_path)[0] + ".jgw"
        world_file = QSaveFile(world_path)
        if not world_file.open(WRITE_ONLY):
            raise RuntimeError(world_file.errorString())
        if world_file.write(payload) != len(payload):
            detail = world_file.errorString()
            world_file.cancelWriting()
            raise RuntimeError(detail)
        if not world_file.commit():
            raise RuntimeError(world_file.errorString())

    def _preview_group(self):
        root = QgsProject.instance().layerTreeRoot()
        group = root.findGroup(RESULT_GROUP_NAME)
        if group is None:
            group = root.findGroup("Historiske Kort På Nettet")
            if group is not None:
                group.setName(RESULT_GROUP_NAME)
            else:
                group = root.insertGroup(0, RESULT_GROUP_NAME)
        group.setExpanded(True)
        return group

    def _add_temp_layer(self, image_path):
        record = self.current_record or {}
        wkt = self._normalized_wkt(record.get("geometri"))
        geometry = QgsGeometry.fromWkt(wkt)
        if geometry.isNull() or geometry.isEmpty():
            self._info("Kortets dækningsområde kunne ikke læses.")
            return
        bounds = geometry.boundingBox()
        if bounds.width() <= 0 or bounds.height() <= 0:
            self._info("Kortets dækningsområde har ikke en anvendelig udstrækning.")
            return
        try:
            width, height = self._image_dimensions(image_path)
            self._write_world_file(image_path, bounds, width, height)
        except Exception as error:
            self._info("Den midlertidige placeringsfil kunne ikke oprettes: {}".format(error))
            return
        title = display_text(record.get("titel"), "Historisk kort")
        layer = QgsRasterLayer(image_path, "[ca.] {}".format(title))
        if not layer.isValid():
            self._info("QGIS kunne ikke åbne den midlertidige rasterfil.")
            return
        layer.setCrs(WGS84)
        layer.setCustomProperty(PREVIEW_LAYER_PROPERTY, "1")
        renderer = layer.renderer()
        if renderer is not None:
            renderer.setOpacity(0.65)
        QgsProject.instance().addMapLayer(layer, False)
        self._preview_group().addLayer(layer)
        self.preview_status.setText("Midlertidigt lag oprettet: {}".format(title))
        self._info("Kortet er vist som midlertidigt lag med omtrentlig placering og 65 % gennemsigtighed.")

    def _has_temp_layers(self):
        for layer in QgsProject.instance().mapLayers().values():
            if display_text(layer.customProperty(PREVIEW_LAYER_PROPERTY)):
                return True
        return False

    def clear_temp_layers(self, checked=False):
        project = QgsProject.instance()
        for layer_id, layer in list(project.mapLayers().items()):
            if display_text(layer.customProperty(PREVIEW_LAYER_PROPERTY)):
                project.removeMapLayer(layer_id)
        self._info("De midlertidige lag er ryddet.")
        self._refresh_buttons()

    def open_web(self, checked=False):
        if self.current_record:
            url = record_url(self.current_record.get("id"))
            if url:
                QDesktopServices.openUrl(QUrl(url))

    def unload(self):
        self.unloading = True
        if self.point_tool is not None and self.canvas.mapTool() is self.point_tool and self.previous_tool is not None:
            self.canvas.setMapTool(self.previous_tool)
        self._cancel_active()
        self._cancel_image()
        if self.session is not None:
            self.session.close()
            self.session = None
        if self.action is not None:
            self.iface.removePluginMenu("&Web", self.action)
            self.iface.removeToolBarIcon(self.action)
            self.action.deleteLater()
        if self.dock is not None:
            self.iface.removeDockWidget(self.dock)
            self.dock.deleteLater()
            self.dock = None
        self.tmp = None
