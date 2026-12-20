"""Dialog overlay DI DALAM jendela aplikasi (bukan window baru): CropDialog dan NameDialog.

Alur dari sisi pemanggil (lihat ProfileManager.change_picture):

    source  = load_image_for_crop(path)
    cropped = CropDialog(jendela_utama, source).exec()   # QImage 200x200, atau None bila batal

Tampilan: isi jendela di belakang di-blur dan diredupkan, lalu kartu solid
bersudut membulat (dengan bayangan lembut) muncul di tengah. Area crop selalu
persegi (1:1): geser gambar untuk memosisikan, scroll / slider untuk zoom.
"""
from PySide6.QtCore import QEvent, QEventLoop, QPointF, QRectF, Qt, Signal
from PySide6.QtGui import QColor, QImage, QImageReader, QPainter, QPainterPath, QPen, QPixmap
from PySide6.QtWidgets import (QApplication, QGraphicsBlurEffect, QGraphicsPixmapItem, QGraphicsScene,
                               QHBoxLayout, QLabel, QLineEdit, QPushButton, QSlider,
                               QVBoxLayout, QWidget)

from appearance import styles as _styles
from appearance import qcolor_text, theme

VIEW = 320            # sisi area crop di layar (px)
OUTPUT_SIZE = 200     # sisi hasil akhir (px)
MAX_ZOOM = 4.0
WORK_MIN_SIDE = 1280  # = VIEW * MAX_ZOOM: lebih besar dari ini tidak menambah detail yang terlihat
WORK_MAX_SIDE = 4096
CARD_WIDTH = 380
CARD_RADIUS = 18
MAX_NAME_LEN = 100    # sama dengan batas yang dipakai networking/sanitize.py


def load_image_for_crop(path: str) -> QImage:
    """Muat gambar (orientasi EXIF diterapkan), normalkan formatnya, dan kecilkan kalau
    terlalu besar supaya geser/zoom tetap ringan. Raise ValueError kalau tidak terbaca."""
    reader = QImageReader(path)
    reader.setAutoTransform(True)
    image = reader.read()
    if image.isNull():
        raise ValueError(f"The image could not be opened: {reader.errorString()}")
    fmt = QImage.Format.Format_ARGB32 if image.hasAlphaChannel() else QImage.Format.Format_RGB32
    image = image.convertToFormat(fmt)
    w, h = image.width(), image.height()
    factor = min(1.0, WORK_MIN_SIDE / min(w, h), WORK_MAX_SIDE / max(w, h))
    if factor < 1.0:
        image = image.scaled(max(1, round(w * factor)), max(1, round(h * factor)),
                             Qt.AspectRatioMode.IgnoreAspectRatio,
                             Qt.TransformationMode.SmoothTransformation)
    return image


class CropWidget(QWidget):
    """Gambar yang bisa digeser dan di-zoom di dalam bingkai persegi tetap."""
    zoomChanged = Signal(int)   # 100..(MAX_ZOOM*100)

    def __init__(self, image: QImage, parent=None):
        super().__init__(parent)
        self.setFixedSize(VIEW, VIEW)
        self._image = image
        self._pixmap = QPixmap.fromImage(image)
        iw, ih = image.width(), image.height()
        self._min_scale = VIEW / min(iw, ih)      # gambar selalu menutup penuh bingkai
        self._zoom = 1.0
        self._scale = self._min_scale
        self._off = QPointF((VIEW - iw * self._scale) / 2, (VIEW - ih * self._scale) / 2)
        self._drag_from = None
        self.setCursor(Qt.CursorShape.OpenHandCursor)

    # ------------------------------------------------------------------
    def _clamp(self):
        w = self._image.width() * self._scale
        h = self._image.height() * self._scale
        x = min(0.0, max(VIEW - w, self._off.x()))
        y = min(0.0, max(VIEW - h, self._off.y()))
        self._off = QPointF(x, y)

    def set_zoom(self, zoom: float, anchor: QPointF = None):
        zoom = max(1.0, min(MAX_ZOOM, zoom))
        if anchor is None:
            anchor = QPointF(VIEW / 2, VIEW / 2)
        # titik gambar yang sedang berada di bawah anchor harus tetap di situ
        ix = (anchor.x() - self._off.x()) / self._scale
        iy = (anchor.y() - self._off.y()) / self._scale
        self._zoom = zoom
        self._scale = self._min_scale * zoom
        self._off = QPointF(anchor.x() - ix * self._scale, anchor.y() - iy * self._scale)
        self._clamp()
        self.update()
        self.zoomChanged.emit(int(round(zoom * 100)))

    # ------------------------------------------------------------------
    def mousePressEvent(self, event):
        if event.button() == Qt.MouseButton.LeftButton:
            self._drag_from = event.position()
            self.setCursor(Qt.CursorShape.ClosedHandCursor)

    def mouseMoveEvent(self, event):
        if self._drag_from is not None:
            pos = event.position()
            self._off = self._off + (pos - self._drag_from)
            self._drag_from = pos
            self._clamp()
            self.update()

    def mouseReleaseEvent(self, event):
        self._drag_from = None
        self.setCursor(Qt.CursorShape.OpenHandCursor)

    def wheelEvent(self, event):
        steps = event.angleDelta().y() / 120.0
        if steps:
            self.set_zoom(self._zoom + 0.15 * steps, event.position())
        event.accept()

    def paintEvent(self, event):
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        p.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform)

        clip = QPainterPath()
        clip.addRoundedRect(QRectF(0, 0, VIEW, VIEW), 14, 14)
        p.setClipPath(clip)
        p.fillRect(self.rect(), QColor(20, 20, 20))

        p.save()
        p.translate(self._off)
        p.scale(self._scale, self._scale)
        p.drawPixmap(0, 0, self._pixmap)
        p.restore()

        # Peredam di luar lingkaran: di chat foto ditampilkan bulat.
        outside = QPainterPath()
        outside.addRect(QRectF(0, 0, VIEW, VIEW))
        circle = QPainterPath()
        circle.addEllipse(QRectF(0, 0, VIEW, VIEW))
        p.fillPath(outside.subtracted(circle), QColor(0, 0, 0, 120))
        p.setPen(QPen(QColor(255, 255, 255, 190), 2))
        p.setBrush(Qt.BrushStyle.NoBrush)
        p.drawEllipse(QRectF(1, 1, VIEW - 2, VIEW - 2))

    # ------------------------------------------------------------------
    def cropped_image(self, size: int = OUTPUT_SIZE) -> QImage:
        """Bagian yang terlihat di bingkai, dikecilkan ke size x size."""
        iw, ih = self._image.width(), self._image.height()
        side = max(1, min(int(round(VIEW / self._scale)), iw, ih))
        x = max(0, min(int(round(-self._off.x() / self._scale)), iw - side))
        y = max(0, min(int(round(-self._off.y() / self._scale)), ih - side))
        img = self._image.copy(x, y, side, side)
        # Kecilkan bertahap (separuh demi separuh) supaya hasilnya halus, tidak bergerigi.
        while img.width() > size * 2:
            img = img.scaled(img.width() // 2, img.height() // 2,
                             Qt.AspectRatioMode.IgnoreAspectRatio,
                             Qt.TransformationMode.SmoothTransformation)
        return img.scaled(size, size, Qt.AspectRatioMode.IgnoreAspectRatio,
                          Qt.TransformationMode.SmoothTransformation)


# ----------------------------------------------------------------------
def _average_color(image: QImage) -> QColor:
    return image.scaled(1, 1, Qt.AspectRatioMode.IgnoreAspectRatio,
                        Qt.TransformationMode.SmoothTransformation).pixelColor(0, 0)


def _blurred(image: QImage, base: QColor, radius: float = 12.0) -> QImage:
    """Blur gambar. `base` mengisi latar supaya tepi tidak memudar jadi transparan."""
    try:
        scene = QGraphicsScene()
        item = QGraphicsPixmapItem(QPixmap.fromImage(image))
        effect = QGraphicsBlurEffect()
        effect.setBlurRadius(radius)
        effect.setBlurHints(QGraphicsBlurEffect.BlurHint.QualityHint)
        item.setGraphicsEffect(effect)
        scene.addItem(item)
        out = QImage(image.size(), QImage.Format.Format_ARGB32_Premultiplied)
        out.fill(base)
        p = QPainter(out)
        scene.render(p, QRectF(out.rect()), QRectF(0, 0, image.width(), image.height()))
        p.end()
        return out
    except Exception:
        w, h = image.width(), image.height()
        small = image.scaled(max(1, w // 12), max(1, h // 12),
                             Qt.AspectRatioMode.IgnoreAspectRatio,
                             Qt.TransformationMode.SmoothTransformation)
        return small.scaled(w, h, Qt.AspectRatioMode.IgnoreAspectRatio,
                            Qt.TransformationMode.SmoothTransformation)


class _Card(QWidget):
    """Kartu solid bersudut membulat. Sudutnya tidak dicat, jadi latar blur tetap terlihat."""

    def __init__(self, fill: QColor, border: QColor, parent=None):
        super().__init__(parent)
        self._fill, self._border = fill, border

    def paintEvent(self, event):
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        p.setPen(QPen(self._border, 1))
        p.setBrush(self._fill)
        p.drawRoundedRect(QRectF(self.rect()).adjusted(0.5, 0.5, -0.5, -0.5), CARD_RADIUS, CARD_RADIUS)


class _OverlayDialog(QWidget):
    """Basis overlay modal di atas `host`: latar blur + kartu solid bersudut membulat.
    Subclass mengisi `self._layout`, memanggil `_add_buttons()`, dan mengisi `_build_result()`."""

    def __init__(self, host: QWidget, title: str, card_width: int = CARD_WIDTH):
        super().__init__(host)
        self.hide()   # sembunyikan dulu sebelum host.grab() agar paintEvent tidak terpanggil saat _backdrop belum ada
        self._host = host
        self._result = None
        self._done = False
        self._loop = None
        self._backdrop = QPixmap()

        # Warna popup dari config.conf: [<tema>.dialog] dan [<tema>.dialog_button].
        d = theme.dialog
        fill, border = QColor(*qcolor_text(d.background)), QColor(*qcolor_text(d.border))
        self._overlay = QColor(*qcolor_text(d.overlay))
        self._text, self._subtle = d.text, d.subtle

        # Latar: tangkap isi jendela SEBELUM overlay tampil, lalu blur.
        shot = host.grab().toImage() if host is not None else QImage()
        if shot.isNull() or shot.width() <= 0 or shot.height() <= 0:
            self._backdrop = QPixmap(1, 1)
            self._backdrop.fill(fill)
        else:
            shot.setDevicePixelRatio(1.0)
            if shot.width() > 900:
                shot = shot.scaledToWidth(900, Qt.TransformationMode.SmoothTransformation)
            avg = _average_color(shot)
            self._backdrop = QPixmap.fromImage(_blurred(shot, avg))

        self._card = _Card(fill, border, self)
        self._card.setFixedWidth(card_width)
        self._layout = QVBoxLayout(self._card)
        self._layout.setContentsMargins(30, 24, 30, 20)
        self._layout.setSpacing(12)
        self._layout.addWidget(self._label(title, size=16, subtle=False, bold=True))

        self.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        self.hide()

    # ------------------------------------------------------------------ pembangun UI
    def _label(self, text: str, size: int = 12, subtle: bool = True, bold: bool = False) -> QLabel:
        label = QLabel()
        label.setTextFormat(Qt.TextFormat.PlainText)    # nama grup/peer dari jaringan: bukan HTML
        label.setText(text)
        label.setWordWrap(True)
        weight = "font-weight: 600;" if bold else ""
        label.setStyleSheet(f"background: transparent; color: {self._subtle if subtle else self._text}; "
                            f"font-size: {size}px; {weight}")
        return label

    def _add_buttons(self, save_text: str = "Save") -> QPushButton:
        row = QHBoxLayout()
        row.addStretch(1)
        cancel = QPushButton("Cancel")
        save = QPushButton(save_text)
        save.setDefault(True)
        for b, kind in ((cancel, "normal"), (save, "primary")):
            b.setCursor(Qt.CursorShape.PointingHandCursor)
            b.setStyleSheet(_styles.dialog_button(theme, kind))
        row.addWidget(cancel)
        row.addWidget(save)
        self._layout.addLayout(row)
        cancel.clicked.connect(lambda: self._finish(False))
        save.clicked.connect(lambda: self._finish(True))
        return save

    # ------------------------------------------------------------------ hook subclass
    def _can_accept(self) -> bool:
        return True

    def _build_result(self):
        raise NotImplementedError

    def _after_show(self):
        pass

    # ------------------------------------------------------------------
    def _center_card(self):
        self._card.adjustSize()
        if self._layout.hasHeightForWidth():
            w = self._card.width()
            self._card.resize(w, self._layout.heightForWidth(w))
        x = (self.width() - self._card.width()) // 2
        y = max(8, (self.height() - self._card.height()) // 2)
        self._card.move(x, y)
        self.update()

    def _finish(self, accepted: bool):
        if self._done:
            return
        if accepted and not self._can_accept():
            return
        self._done = True
        if accepted:
            self._result = self._build_result()
        if self._loop is not None:
            self._loop.quit()

    def exec(self):
        """Tampilkan dan tunggu. Return hasil dialog, atau None bila dibatalkan."""
        if self._host is None:
            self.deleteLater()
            return None
        self._host.installEventFilter(self)
        self.setGeometry(self._host.rect())
        self.show()
        self.raise_()
        self._center_card()
        self.setFocus()
        self._after_show()

        if not self._done:
            loop = QEventLoop()
            self._loop = loop
            self.destroyed.connect(loop.quit)   # jendela utama ditutup saat popup terbuka
            app = QApplication.instance()
            if app is not None:
                app.aboutToQuit.connect(loop.quit)
            try:
                loop.exec()
            finally:
                try:
                    self.destroyed.disconnect(loop.quit)
                except (RuntimeError, TypeError):
                    pass
                if app is not None:
                    try:
                        app.aboutToQuit.disconnect(loop.quit)
                    except (RuntimeError, TypeError):
                        pass
                self._loop = None

        result = self._result
        try:
            self._host.removeEventFilter(self)
            self.hide()
            self.deleteLater()
        except RuntimeError:
            pass
        return result

    # ------------------------------------------------------------------
    def eventFilter(self, obj, event):
        if obj is self._host:
            etype = event.type()
            if etype == QEvent.Type.Resize:
                self.setGeometry(self._host.rect())
                self._center_card()
            elif etype in (QEvent.Type.Hide, QEvent.Type.Close):
                self._finish(False)
        return False

    def focusNextPrevChild(self, next_child: bool) -> bool:
        """Jaga fokus Tab tetap di dalam kartu dialog, jangan bocor ke host di belakang."""
        chain = [w for w in self._card.findChildren(QWidget)
                 if w.isVisibleTo(self._card) and w.isEnabled()
                 and (w.focusPolicy() & Qt.FocusPolicy.TabFocus)]
        if not chain:
            return False
        cur = self.focusWidget()
        if cur in chain:
            idx = (chain.index(cur) + (1 if next_child else -1)) % len(chain)
        else:
            idx = 0 if next_child else len(chain) - 1
        chain[idx].setFocus(Qt.FocusReason.TabFocusReason)
        return True

    def keyPressEvent(self, event):
        if event.key() == Qt.Key.Key_Escape:
            self._finish(False)
        elif event.key() in (Qt.Key.Key_Return, Qt.Key.Key_Enter):
            focused = self.focusWidget()
            if isinstance(focused, QPushButton):
                focused.click()
            else:
                self._finish(True)
        else:
            super().keyPressEvent(event)

    def mousePressEvent(self, event):
        event.accept()   # klik di luar kartu tidak tembus ke UI di belakang

    def mouseDoubleClickEvent(self, event):
        event.accept()

    def wheelEvent(self, event):
        event.accept()

    def contextMenuEvent(self, event):
        event.accept()

    def paintEvent(self, event):
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        if not self._backdrop.isNull():
            p.drawPixmap(self.rect(), self._backdrop)
        p.fillRect(self.rect(), self._overlay)   # lapisan peredam (dialog.overlay)

        # Bayangan lembut berlapis di bawah kartu
        r = QRectF(self._card.geometry())
        p.setPen(Qt.PenStyle.NoPen)
        p.setBrush(QColor(0, 0, 0, 11))
        for i in range(1, 10):
            p.drawRoundedRect(r.adjusted(-i * 2, -i * 2 + 8, i * 2, i * 2 + 8),
                              CARD_RADIUS + i * 2, CARD_RADIUS + i * 2)


class CropDialog(_OverlayDialog):
    """Crop foto 1:1. exec() -> QImage OUTPUT_SIZE x OUTPUT_SIZE, atau None."""

    def __init__(self, host: QWidget, image: QImage, title: str = "Set Profile Photo"):
        super().__init__(host, title)

        self._crop = CropWidget(image)
        self._layout.addWidget(self._crop, 0, Qt.AlignmentFlag.AlignHCenter)
        self._layout.addWidget(self._label("Drag the image to position it. In chats, the photo is shown as a circle."))

        zoom_row = QHBoxLayout()
        self._slider = QSlider(Qt.Orientation.Horizontal)
        self._slider.setRange(100, int(MAX_ZOOM * 100))
        self._slider.setValue(100)
        self._slider.setFixedHeight(20)
        self._slider.setStyleSheet(self._slider_style())
        zoom_row.addWidget(self._label("Zoom"))
        zoom_row.addWidget(self._slider, 1)
        self._layout.addLayout(zoom_row)

        self._add_buttons()

        self._slider.valueChanged.connect(lambda v: self._crop.set_zoom(v / 100.0))
        self._crop.zoomChanged.connect(self._sync_slider)

    def _slider_style(self) -> str:
        groove = theme.dialog.input_border
        return f"""
            QSlider {{ background: transparent; }}
            QSlider::groove:horizontal {{ height: 3px; background: {groove}; border-radius: 1px; }}
            QSlider::sub-page:horizontal {{ background: {self._text}; border-radius: 1px; }}
            QSlider::add-page:horizontal {{ background: transparent; }}
            QSlider::handle:horizontal {{
                background: {self._text}; width: 12px; height: 12px;
                margin: -5px 0; border: none; border-radius: 6px;
            }}
        """

    def _sync_slider(self, value: int):
        self._slider.blockSignals(True)
        self._slider.setValue(value)
        self._slider.blockSignals(False)

    def _build_result(self):
        return self._crop.cropped_image(OUTPUT_SIZE)


class NameDialog(_OverlayDialog):
    """Ganti nama. exec() -> str (sudah di-strip, tidak kosong), atau None."""

    def __init__(self, host: QWidget, current: str, title: str = "Change Name"):
        super().__init__(host, title, card_width=360)

        self._layout.addWidget(self._label("Enter your new name:"))
        self._edit = QLineEdit(current)
        self._edit.setMaxLength(MAX_NAME_LEN)
        self._edit.setStyleSheet(self._edit_style())
        self._layout.addWidget(self._edit)

        self._save = self._add_buttons()
        self._edit.textChanged.connect(self._refresh)
        self._edit.returnPressed.connect(lambda: self._finish(True))
        self._refresh()

    def _edit_style(self) -> str:
        return _styles.dialog_input(theme)

    def _refresh(self):
        self._save.setEnabled(self._can_accept())

    def _can_accept(self) -> bool:
        return bool(self._edit.text().strip())

    def _build_result(self):
        return self._edit.text().strip()

    def _after_show(self):
        self._edit.setFocus()
        self._edit.selectAll()
