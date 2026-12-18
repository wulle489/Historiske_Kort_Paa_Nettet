"""Zoomable archive preview with locally rendered, bounded viewport tiles."""
import math

from qgis.PyQt.QtCore import (
    QObject, QPointF, QRect, QRectF, QRunnable, QSize, QThreadPool, QTimer, Qt, pyqtSignal,
)
from qgis.PyQt.QtGui import (
    QColor,
    QImage,
    QPainter,
    QImageReader,
    QBrush,
    QPen,
    QPixmap,
    QTransform,
)
from qgis.PyQt.QtWidgets import (
    QGraphicsPixmapItem,
    QGraphicsRectItem,
    QGraphicsScene,
    QGraphicsView,
    QLabel,
    QSizePolicy,
)


def _qt_enum(scope_name, member_name):
    scope = getattr(Qt, scope_name, None)
    if scope is not None and hasattr(scope, member_name):
        return getattr(scope, member_name)
    return getattr(Qt, member_name)


def _class_enum(owner, scope_name, member_name):
    scope = getattr(owner, scope_name, None)
    if scope is not None and hasattr(scope, member_name):
        return getattr(scope, member_name)
    return getattr(owner, member_name)


MIDDLE_BUTTON = _qt_enum("MouseButton", "MiddleButton")
ALIGN_CENTER = _qt_enum("AlignmentFlag", "AlignCenter")
KEEP_ASPECT_RATIO = _qt_enum("AspectRatioMode", "KeepAspectRatio")
SMOOTH_TRANSFORMATION = _qt_enum("TransformationMode", "SmoothTransformation")
SCROLLBAR_ALWAYS_OFF = _qt_enum("ScrollBarPolicy", "ScrollBarAlwaysOff")
NO_PEN = _qt_enum("PenStyle", "NoPen")
SIZE_EXPANDING = _class_enum(QSizePolicy, "Policy", "Expanding")
SCROLL_HAND_DRAG = _class_enum(QGraphicsView, "DragMode", "ScrollHandDrag")
ANCHOR_UNDER_MOUSE = _class_enum(
    QGraphicsView, "ViewportAnchor", "AnchorUnderMouse"
)
ANCHOR_VIEW_CENTER = _class_enum(
    QGraphicsView, "ViewportAnchor", "AnchorViewCenter"
)


class _Rendered(QObject):
    done = pyqtSignal(object, object)


class _ReadRegion(QRunnable):
    """Read one buffered visible region, keeping JPEG decoding off the UI thread."""

    def __init__(self, path, descriptor):
        super().__init__()
        self.path = path
        self.descriptor = descriptor
        self.signal = _Rendered()

    def run(self):
        reader = QImageReader(self.path)
        _, rect, size = self.descriptor
        reader.setClipRect(rect)
        reader.setScaledSize(size)
        self.signal.done.emit(self.descriptor, reader.read())


class IiifTileView(QGraphicsView):
    """Same controls and image coordinates as the former remote IIIF view."""

    zoomChanged = pyqtSignal(int)
    rotationChanged = pyqtSignal(int)
    previewAvailabilityChanged = pyqtSignal(bool)
    infoLoaded = pyqtSignal(object)
    statusChanged = pyqtSignal(str)
    viewStateChanged = pyqtSignal(object)

    MIN_SCALE = 0.0005
    MAX_SCALE = 12.0
    def __init__(self, parent=None):
        super().__init__(parent)
        self._preview_scene = QGraphicsScene(self)
        self.setScene(self._preview_scene)
        self._image_root = None
        self._local_path = ""
        self._source_url = ""
        self._generation = 0
        self._rendering = False
        self._next_region = None
        self._last_region = None
        self._region_item = None
        self._image_width = 0
        self._image_height = 0
        self._info = {}
        self._has_preview = False
        self._fit_to_view = True
        self._rotation = 0.0
        self._rotating = False
        self._rotation_last_position = None
        self._rotation_started_fitted = False
        self._applying_view_state = False
        self._changing_view = False

        self.setMinimumHeight(280)
        self.setSizePolicy(SIZE_EXPANDING, SIZE_EXPANDING)
        self.setAlignment(ALIGN_CENTER)
        self.setDragMode(SCROLL_HAND_DRAG)
        self.setTransformationAnchor(ANCHOR_UNDER_MOUSE)
        self.setResizeAnchor(ANCHOR_VIEW_CENTER)
        self.setHorizontalScrollBarPolicy(SCROLLBAR_ALWAYS_OFF)
        self.setVerticalScrollBarPolicy(SCROLLBAR_ALWAYS_OFF)
        self.setBackgroundBrush(QColor("#252525"))
        self.setStyleSheet(
            "QGraphicsView { background-color: #252525; "
            "border: 1px solid #666666; }"
        )

        self._message_label = QLabel(self.viewport())
        self._message_label.setAlignment(ALIGN_CENTER)
        self._message_label.setWordWrap(True)
        self._message_label.setStyleSheet(
            "QLabel { background: transparent; color: #dddddd; padding: 18px; }"
        )

        self._tile_timer = QTimer(self)
        self._tile_timer.setSingleShot(True)
        self._tile_timer.timeout.connect(self._refresh_tiles)
        self._state_timer = QTimer(self)
        self._state_timer.setSingleShot(True)
        self._state_timer.timeout.connect(self._emit_view_state)
        self.horizontalScrollBar().valueChanged.connect(self._viewport_changed)
        self.verticalScrollBar().valueChanged.connect(self._viewport_changed)
        self.showMessage("Markér et kort for at se et preview.")

    # ------------------------------------------------------------------
    # Public source and quality API
    # ------------------------------------------------------------------
    def sourceUrl(self):
        return self._source_url

    def localPath(self):
        return self._local_path

    def visibleImage(self):
        """Render the visible image area, not the viewport controls or pending tiles."""
        if not self._has_preview or self._image_root is None:
            return QImage()
        transform = self._image_root.deviceTransform(self.viewportTransform())
        frame = QRectF(self.viewport().rect())
        source = self._image_root.rect()
        bounds = transform.mapRect(source).intersected(frame)
        inverse, valid = transform.inverted()
        if not valid or bounds.isEmpty():
            return QImage()
        rect = inverse.mapRect(bounds).toAlignedRect().intersected(source.toRect())
        if rect.isEmpty():
            return QImage()
        factor = min(3200 / max(bounds.width(), bounds.height()),
                     1.0 / max(0.0005, abs(self.transform().m11())))
        target = QSize(max(1, round(bounds.width() * factor)),
                       max(1, round(bounds.height() * factor)))
        ratio = min(1.0, math.sqrt(12000000 / (rect.width() * rect.height())))
        reader = QImageReader(self._local_path)
        reader.setClipRect(rect)
        reader.setScaledSize(QSize(max(1, round(rect.width() * ratio)),
                                   max(1, round(rect.height() * ratio))))
        region = reader.read()
        if region.isNull():
            return QImage()
        result = QImage(target, QImage.Format.Format_RGB32)
        result.fill(QColor("white"))
        painter = QPainter(result)
        try:
            painter.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform)
            painter.scale(factor, factor)
            painter.translate(-bounds.left(), -bounds.top())
            painter.setTransform(transform, True)
            painter.drawImage(QRectF(rect), region)
        finally:
            painter.end()
        return result

    def loadLocal(self, path, url, size, media, state=None):
        self.cancelRequests()
        self._clear_scene_content()
        self._source_url = url
        self._local_path = path
        self._image_width = size.width()
        self._image_height = size.height()
        self._info = {"width": media.get("width") or size.width(),
                      "height": media.get("height") or size.height()}
        self._create_image_root(size.width(), size.height())
        self.infoLoaded.emit(dict(self._info))
        self.statusChanged.emit("Preview · {} × {} px".format(size.width(), size.height()))
        if state:
            self.applyViewState(state)
        else:
            self.fitPreview()

    def currentInfo(self):
        return dict(self._info)

    def hasPreview(self):
        return self._has_preview

    def cancelRequests(self):
        self._generation += 1
        self._tile_timer.stop()
        self._next_region = self._last_region = None

    def showMessage(self, message):
        had_preview = self._has_preview
        self.cancelRequests()
        self._clear_scene_content()
        self._source_url = ""
        self._local_path = ""
        self._info = {}
        self._has_preview = False
        self._fit_to_view = True
        self.resetTransform()
        self._rotation = 0.0
        self._show_overlay_message(message)
        self.zoomChanged.emit(0)
        self.rotationChanged.emit(0)
        if had_preview:
            self.previewAvailabilityChanged.emit(False)

    # ------------------------------------------------------------------
    # Navigation
    # ------------------------------------------------------------------
    def fitPreview(self, checked=False):
        del checked
        if not self._has_preview or self._image_root is None:
            return
        self._fit_to_view = True
        self._changing_view = True
        try:
            self.resetTransform()
            self.fitInView(self._image_root.sceneBoundingRect(), KEEP_ASPECT_RATIO)
        finally:
            self._changing_view = False
        self._after_view_change()

    def actualSize(self, checked=False):
        del checked
        if not self._has_preview or self._image_root is None:
            return
        self._fit_to_view = False
        self._changing_view = True
        try:
            self.resetTransform()
            center = self._image_root.mapToScene(
                QPointF(self._image_width / 2.0, self._image_height / 2.0)
            )
            self.centerOn(center)
        finally:
            self._changing_view = False
        self._after_view_change()

    def zoomBy(self, factor):
        if not self._has_preview or factor <= 0:
            return
        current_scale = abs(self.transform().m11()) or 1.0
        target_scale = max(
            self.MIN_SCALE, min(self.MAX_SCALE, current_scale * float(factor))
        )
        if abs(target_scale - current_scale) < 0.000001:
            return
        self._fit_to_view = False
        applied = target_scale / current_scale
        self.scale(applied, applied)
        self._after_view_change()

    def rotateBy(self, degrees, refit=None):
        if not self._has_preview or not degrees or self._image_root is None:
            return
        was_fitted = self._fit_to_view if refit is None else bool(refit)
        self._set_rotation(self._rotation + float(degrees))
        self._update_scene_rect()
        if was_fitted:
            self.fitPreview()
        else:
            self._fit_to_view = False
            self._after_view_change()

    def resetRotation(self, checked=False):
        del checked
        if not self._has_preview:
            return
        was_fitted = self._fit_to_view
        self._set_rotation(0.0)
        self._update_scene_rect()
        if was_fitted:
            self.fitPreview()
        else:
            self._after_view_change()

    def rotation(self):
        return self._rotation

    def viewState(self):
        if not self._has_preview or self._image_root is None:
            return {}
        viewport_width = max(1, self.viewport().width())
        center_scene = self.mapToScene(self.viewport().rect().center())
        center_image = self._image_root.mapFromScene(center_scene)
        return {
            "center_x": center_image.x() / float(max(1, self._image_width)),
            "center_y": center_image.y() / float(max(1, self._image_height)),
            "relative_zoom": abs(self.transform().m11())
            * self._image_width
            / float(viewport_width),
            "rotation": self._rotation,
        }

    def applyViewState(self, state):
        if not state or not self._has_preview or self._image_root is None:
            return
        self._applying_view_state = True
        self._changing_view = True
        try:
            self._set_rotation(float(state.get("rotation", self._rotation)))
            self._update_scene_rect()
            relative_zoom = max(0.0001, float(state.get("relative_zoom", 1.0)))
            target_scale = relative_zoom * max(1, self.viewport().width()) / float(
                max(1, self._image_width)
            )
            target_scale = max(self.MIN_SCALE, min(self.MAX_SCALE, target_scale))
            self.resetTransform()
            self.scale(target_scale, target_scale)
            x = float(state.get("center_x", 0.5)) * self._image_width
            y = float(state.get("center_y", 0.5)) * self._image_height
            self.centerOn(self._image_root.mapToScene(QPointF(x, y)))
            self._fit_to_view = False
            self._emit_zoom()
            self._schedule_tiles(0)
        finally:
            self._changing_view = False
            self._applying_view_state = False

    # ------------------------------------------------------------------
    # Qt events
    # ------------------------------------------------------------------
    def wheelEvent(self, event):
        if not self._has_preview:
            super().wheelEvent(event)
            return
        angle_delta = event.angleDelta()
        pixel_delta = event.pixelDelta()
        horizontal = pixel_delta.x() if pixel_delta.x() else angle_delta.x()
        vertical = pixel_delta.y() if pixel_delta.y() else angle_delta.y()
        if horizontal and abs(horizontal) >= abs(vertical):
            factor = 0.4 if pixel_delta.x() else 0.125
            self.rotateBy(horizontal * factor)
            event.accept()
            return
        if not vertical:
            event.ignore()
            return
        divisor = 120.0 if not pixel_delta.y() else 80.0
        self.zoomBy(1.25 ** (vertical / divisor))
        event.accept()

    def mousePressEvent(self, event):
        if self._has_preview and event.button() == MIDDLE_BUTTON:
            self._rotating = True
            self._rotation_last_position = self._event_position(event)
            self._rotation_started_fitted = self._fit_to_view
            event.accept()
            return
        super().mousePressEvent(event)

    def mouseMoveEvent(self, event):
        if self._rotating and self._rotation_last_position is not None:
            position = self._event_position(event)
            delta_x = position.x() - self._rotation_last_position.x()
            self._rotation_last_position = position
            if delta_x:
                self.rotateBy(delta_x * 0.4, refit=False)
            event.accept()
            return
        super().mouseMoveEvent(event)

    def mouseReleaseEvent(self, event):
        if self._rotating and event.button() == MIDDLE_BUTTON:
            self._rotating = False
            self._rotation_last_position = None
            if self._rotation_started_fitted:
                self.fitPreview()
            self._rotation_started_fitted = False
            event.accept()
            return
        super().mouseReleaseEvent(event)

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self._message_label.setGeometry(self.viewport().rect())
        if self._has_preview and self._fit_to_view:
            self.fitPreview()
        else:
            self._schedule_tiles()

    # ------------------------------------------------------------------
    # Local, zoom-dependent rendering
    # ------------------------------------------------------------------
    def _refresh_tiles(self):
        if not self._has_preview or self._image_root is None or not self._local_path:
            return
        polygon = self.mapToScene(self.viewport().rect())
        visible = self._image_root.mapFromScene(polygon).boundingRect()
        bounds = QRect(0, 0, self._image_width, self._image_height)
        scale = min(1.0, abs(self.transform().m11()) * self.devicePixelRatioF())
        margin = int(128 / max(0.001, scale))
        rect = visible.toAlignedRect().adjusted(-margin, -margin, margin, margin)
        rect = rect.intersected(bounds)
        if rect.isEmpty():
            return
        # A single coalesced tile for the viewport avoids re-decoding a
        # progressive JPEG from the beginning for every 512 px tile.
        scale = min(scale, math.sqrt(10000000 / (rect.width() * rect.height())))
        size = QSize(max(1, round(rect.width() * scale)), max(1, round(rect.height() * scale)))
        descriptor = (self._generation, rect, size)
        if self._rendering:
            self._next_region = descriptor
            return
        if descriptor == self._last_region:
            return
        self._rendering = True
        reader = _ReadRegion(self._local_path, descriptor)
        reader.signal.done.connect(self._region_finished)
        QThreadPool.globalInstance().start(reader)

    def _region_finished(self, descriptor, image):
        self._rendering = False
        generation, rect, _ = descriptor
        if generation == self._generation and self._image_root is not None:
            if image.isNull():
                self.statusChanged.emit("Billedet kunne ikke vises. Vælg en mindre størrelse.")
            else:
                self._last_region = descriptor
                if self._region_item is None:
                    self._region_item = QGraphicsPixmapItem(self._image_root)
                    self._region_item.setTransformationMode(SMOOTH_TRANSFORMATION)
                    self._region_item.setZValue(1)
                self._region_item.setPixmap(QPixmap.fromImage(image))
                self._region_item.setPos(rect.x(), rect.y())
                self._region_item.setTransform(QTransform.fromScale(
                    rect.width() / image.width(), rect.height() / image.height()
                ))
        if self._next_region is not None:
            self._next_region = None
            self._schedule_tiles(0)

    def _create_image_root(self, width, height):
        had_preview = self._has_preview
        self._preview_scene.clear()
        self._region_item = None
        self._image_root = QGraphicsRectItem(QRectF(0, 0, width, height))
        self._image_root.setBrush(QBrush(QColor("#343434")))
        self._image_root.setPen(QPen(NO_PEN))
        self._image_root.setTransformOriginPoint(width / 2.0, height / 2.0)
        self._preview_scene.addItem(self._image_root)
        self._set_rotation(0.0)
        self._has_preview = True
        self._fit_to_view = True
        self._message_label.hide()
        self._update_scene_rect()
        if not had_preview:
            self.previewAvailabilityChanged.emit(True)

    def _clear_scene_content(self):
        self._preview_scene.clear()
        self._image_root = None
        self._region_item = None
        self._image_width = 0
        self._image_height = 0
        self._has_preview = False
        self._rotation = 0.0

    def _show_overlay_message(self, message):
        self._message_label.setText(message)
        self._message_label.setGeometry(self.viewport().rect())
        self._message_label.show()
        self._message_label.raise_()

    def _viewport_changed(self, *args):
        del args
        if self._has_preview:
            if not self._changing_view:
                self._fit_to_view = False
            self._schedule_tiles()
            self._schedule_state_emit()

    def _after_view_change(self):
        self._emit_zoom()
        self._schedule_tiles(0)
        self._schedule_state_emit()

    def _schedule_tiles(self, delay=35):
        if self._has_preview:
            self._tile_timer.start(max(0, int(delay)))

    def _schedule_state_emit(self):
        if not self._applying_view_state:
            self._state_timer.start(20)

    def _emit_zoom(self):
        self.zoomChanged.emit(int(round(abs(self.transform().m11()) * 100)))

    def _emit_view_state(self):
        if not self._applying_view_state:
            state = self.viewState()
            if state:
                self.viewStateChanged.emit(state)

    def _set_rotation(self, degrees):
        normalized = float(degrees) % 360.0
        if abs(normalized - 360.0) < 0.001:
            normalized = 0.0
        self._rotation = normalized
        if self._image_root is not None:
            self._image_root.setRotation(normalized)
        self.rotationChanged.emit(int(round(normalized)) % 360)

    def _update_scene_rect(self):
        if self._image_root is not None:
            self._preview_scene.setSceneRect(self._image_root.sceneBoundingRect())

    @staticmethod
    def _event_position(event):
        return event.position() if hasattr(event, "position") else event.pos()

