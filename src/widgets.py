"""
Custom Widgets for DBI Backend
"""
from pathlib import Path
from PyQt6.QtWidgets import (
    QTreeWidget, QTreeWidgetItem, QSplitterHandle, QSplitter,
    QStyledItemDelegate, QCheckBox, QProgressBar, QWidget,
    QDialog, QVBoxLayout, QLabel, QPushButton, QHBoxLayout,
    QHeaderView, QAbstractItemView, QApplication, QFrame, QSizePolicy, QToolTip
)
from PyQt6.QtCore import Qt, pyqtSignal, QRectF, QRect, QMimeData, QPoint, QTimer, QEvent, QSize
from PyQt6.QtGui import (
    QColor, QPainter, QBrush, QWheelEvent, QLinearGradient,
    QDrag, QPixmap, QPalette, QFontMetrics, QPen
)
from .queue_manager import STATUS_PROCESS, STATUS_DONE

ROW_DRAG_MIME = "application/x-dbibackend-drag-path"

# Custom data roles used to cache state on items so the sort comparator and
# count-label updates don't have to walk the widget tree on every read.
CHECKED_ROLE = Qt.ItemDataRole.UserRole + 1
IS_FOLDER_ROLE = Qt.ItemDataRole.UserRole + 2
FILE_PATH_ROLE = Qt.ItemDataRole.UserRole + 3
IS_CONFLICT_ROLE = Qt.ItemDataRole.UserRole + 4
LABEL_ROLE = Qt.ItemDataRole.UserRole + 5      # shown instead of the text; text(1) stays the key of the queue


def row_label(item) -> str:
    """The name of a row for people."""
    return item.data(1, LABEL_ROLE) or item.text(1)


class FileTreeWidgetItem(QTreeWidgetItem):
    """Queue row. The tree never sorts itself: its order is the install queue."""


class CustomSplitterHandle(QSplitterHandle):
    """Custom splitter handle with modern styling"""
    def __init__(self, orientation, parent):
        super().__init__(orientation, parent)
        self.is_collapsed = False

    def mouseDoubleClickEvent(self, event):
        splitter = self.splitter()
        sizes = splitter.sizes()
        handle_index = splitter.indexOf(self)
        if handle_index > 0 and handle_index < len(sizes):
            widget_after_index = handle_index
            if sizes[widget_after_index] == 0:
                new_sizes = sizes.copy()
                new_sizes[widget_after_index] = 200
                max_index = sizes.index(max(sizes))
                if new_sizes[max_index] > 200: new_sizes[max_index] -= 200
                splitter.setSizes(new_sizes)
            else:
                new_sizes = sizes.copy()
                if widget_after_index > 0: new_sizes[widget_after_index-1] += new_sizes[widget_after_index]
                new_sizes[widget_after_index] = 0
                splitter.setSizes(new_sizes)

    def paintEvent(self, event):
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        rect = self.rect()
        if self.is_collapsed:
            painter.fillRect(rect, QColor('#2196F3'))
        else:
            grip_color = self.palette().text().color()
            grip_color.setAlpha(60) 
            painter.setBrush(QBrush(grip_color))
            painter.setPen(Qt.PenStyle.NoPen)
            cx, cy, radius, spacing = rect.center().x(), rect.center().y(), 2.0, 8
            if self.orientation() == Qt.Orientation.Vertical:
                for offset in [-spacing, 0, spacing]: painter.drawEllipse(QRectF(cx-radius+offset, cy-radius, radius*2, radius*2))
            else:
                for offset in [-spacing, 0, spacing]: painter.drawEllipse(QRectF(cx-radius, cy-radius+offset, radius*2, radius*2))


class CustomSplitter(QSplitter):
    """Custom splitter that uses custom handles"""
    sizes_changed = pyqtSignal()
    def createHandle(self): return CustomSplitterHandle(self.orientation(), self)
    def setSizes(self, sizes): super().setSizes(sizes); self.sizes_changed.emit()


class CheckBoxHeaderView(QHeaderView):
    """Header view hosting a 3-state 'select all' checkbox aligned inside column 0."""

    def __init__(self, orientation=Qt.Orientation.Horizontal, parent=None):
        super().__init__(orientation, parent)
        self.checkbox = QCheckBox(self)
        self.checkbox.setTristate(True)
        self.checkbox.setChecked(False)
        self.checkbox.setCursor(Qt.CursorShape.PointingHandCursor)
        self.sectionResized.connect(self.update_checkbox_geometry)
        self.geometriesChanged.connect(self.update_checkbox_geometry)

    def update_checkbox_geometry(self, *args):
        if self.count() == 0:
            return
        x = self.sectionViewportPosition(0)
        w = self.sectionSize(0)
        h = self.height()
        if self.isSectionHidden(0) or x + w <= 0 or x >= self.width():
            self.checkbox.setVisible(False)
            return
        self.checkbox.setVisible(True)
        cb_size = self.checkbox.sizeHint()
        cb_x = x + max(0, (w - cb_size.width()) // 2)
        cb_y = max(0, (h - cb_size.height()) // 2)
        self.checkbox.setGeometry(cb_x, cb_y, cb_size.width(), cb_size.height())

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self.update_checkbox_geometry()


class ElidingLabel(QLabel):
    """QLabel that smoothly elides overflowing text on narrow layouts without clipping."""

    def __init__(self, text="", parent=None):
        super().__init__(text, parent)
        self._full_text = text
        self.setMinimumWidth(0)

    def setText(self, text: str):
        self._full_text = text
        self.setToolTip(text)
        self.update_elided_text()

    def fullText(self) -> str:
        return self._full_text

    def update_elided_text(self):
        if not self._full_text:
            super().setText("")
            return
        metrics = self.fontMetrics()
        avail_width = max(0, self.width() - 4)
        if avail_width <= 0:
            super().setText(self._full_text)
            return
        elided = metrics.elidedText(self._full_text, Qt.TextElideMode.ElideRight, avail_width)
        super().setText(elided)

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self.update_elided_text()


class ZoomableTreeWidget(QTreeWidget):
    """QTreeWidget with Ctrl+Wheel zoom, context awareness, and queue drag-and-drop reordering."""
    space_pressed = pyqtSignal()
    hover_left = pyqtSignal()  # the mouse left the rows (pairs with itemEntered)

    def __init__(self, main_window):
        super().__init__(main_window)
        self.file_manager = getattr(main_window, 'file_manager', None)
        self.zoom_level = 0
        self.base_font_size = 9
        self.min_zoom = -5
        self.max_zoom = 10
        self.setSortingEnabled(False)
        self.header().setSortIndicatorShown(False)
        self.setAcceptDrops(True)
        self._row_press = None  # (press pos, item) while a press may become a row drag
        self.drop_marker = QFrame(self.viewport())  # blue line where a dragged row will land
        self.drop_marker.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)
        self.drop_marker.setFixedHeight(2)
        self.drop_marker.setStyleSheet("background: #2196F3;")
        self.drop_marker.hide()

        # The package being installed stays on screen: when its row is scrolled
        # out of view, this strip shows it pinned over the first row. A child of
        # the tree, not of the viewport, so scrolling does not move it.
        self.active_banner = QLabel(self)
        self.active_banner.hide()
        self.active_banner.setCursor(Qt.CursorShape.PointingHandCursor)
        self.active_banner.setToolTip('Installing now. Click to scroll to it.')
        self.active_banner.mousePressEvent = lambda e: self._scroll_to_active()
        self._banner_timer = QTimer(self)
        self._banner_timer.timeout.connect(self.refresh_active_banner)
        self._banner_timer.start(300)  # ponytail: polled; cheap, no signal plumbing

    def _active_item(self):
        win = self.window()
        session = getattr(getattr(win, 'server_manager', None), 'session', None)
        fm = getattr(win, 'file_manager', None)
        name = getattr(session, 'current_processing_file', None)
        if not (fm and name):
            return None
        item = fm.item_map.get(name)
        # only while it is installing; a finished row is not pinned
        return item if item is not None and (item.data(4, Qt.ItemDataRole.UserRole) or 0) == 1 else None

    def _scroll_to_active(self):
        item = self._active_item()
        if item is not None:
            self.scrollToItem(item, QTreeWidget.ScrollHint.PositionAtCenter)

    def refresh_active_banner(self):
        item = self._active_item()
        rect = self.visualItemRect(item) if item is not None else QRect()
        vp = self.viewport().rect()
        if item is None or (rect.isValid() and vp.contains(rect)):
            self.active_banner.hide()
            return
        name = item.text(1)
        delegate = getattr(self.window(), 'progress_delegate', None)
        pct = delegate.progress_data.get(name, 0) if delegate else 0
        combo = self.itemWidget(item, 3)
        target = combo.currentText() if combo is not None and hasattr(combo, 'currentText') else ''
        self.active_banner.setText(f'🔄  {row_label(item)}   →  {target}   {pct}%')
        p = max(0.001, min(0.998, pct / 100))
        base = self.palette().color(QPalette.ColorRole.Base).name()
        text = self.palette().color(QPalette.ColorRole.Text).name()
        self.active_banner.setStyleSheet(
            f'QLabel {{ padding: 0 8px; color: {text}; font-weight: bold; border-bottom: 2px solid #2196F3;'
            f' background: qlineargradient(x1:0, y1:0, x2:1, y2:0, stop:0 #1f5f8f, stop:{p:.3f} #1f5f8f,'
            f' stop:{p + 0.001:.3f} {base}, stop:1 {base}); }}')
        g = self.viewport().geometry()
        h = rect.height() if rect.height() > 0 else self.fontMetrics().height() + 10
        self.active_banner.setGeometry(g.x(), g.y(), g.width(), h)
        self.active_banner.show()
        self.active_banner.raise_()

    def leaveEvent(self, event):
        self.hover_left.emit()
        super().leaveEvent(event)

    def wheelEvent(self, event: QWheelEvent):
        if event.modifiers() == Qt.KeyboardModifier.ControlModifier:
            delta = event.angleDelta().y()
            if delta > 0: self.zoom_level = min(self.zoom_level + 1, self.max_zoom)
            else: self.zoom_level = max(self.zoom_level - 1, self.min_zoom)
            self.apply_zoom()
            event.accept()
        else:
            super().wheelEvent(event)

    def apply_zoom(self):
        new_size = self.base_font_size + self.zoom_level
        font = self.font()
        font.setPointSize(new_size)
        self.setFont(font)
        self.setStyleSheet(f"QTreeWidget {{ font-size: {new_size}pt; }}")

    def keyPressEvent(self, event):
        if event.key() == Qt.Key.Key_Space and not event.modifiers():
            self.space_pressed.emit()
            event.accept()
            return
        super().keyPressEvent(event)

    def dragEnterEvent(self, event):
        if event.mimeData().hasFormat("application/x-dbibackend-drag-path") or event.mimeData().hasUrls():
            event.acceptProposedAction()
        else:
            super().dragEnterEvent(event)

    def _is_row_draggable(self, item) -> bool:
        """Same rule as the drag handle: not installing, not installed, not a conflict, has a path."""
        if not item.data(5, FILE_PATH_ROLE) or item.data(0, IS_CONFLICT_ROLE):
            return False
        return (item.data(4, Qt.ItemDataRole.UserRole) or 0) not in (STATUS_PROCESS, STATUS_DONE)

    def start_row_drag(self, item):
        """Drag one queue row. dropEvent reorders the queue. QDrag.exec() returns after drop or cancel."""
        p_str = item.data(5, FILE_PATH_ROLE)
        if not p_str:
            return
        mime = QMimeData()
        mime.setData(ROW_DRAG_MIME, p_str.encode('utf-8'))
        is_child = item.parent() is not None
        mime.setData("application/x-dbibackend-drag-kind", b"child" if is_child else b"top")
        if is_child:
            parent_p_str = item.parent().data(5, FILE_PATH_ROLE) or ""
            mime.setData("application/x-dbibackend-drag-parent", parent_p_str.encode('utf-8'))

        pixmap = QPixmap(160, 24)
        pixmap.fill(QColor(33, 150, 243, 180))
        painter = QPainter(pixmap)
        painter.setPen(Qt.GlobalColor.white)
        font = painter.font()
        font.setPointSize(9)
        painter.setFont(font)
        elided = painter.fontMetrics().elidedText(row_label(item), Qt.TextElideMode.ElideMiddle, 150)
        painter.drawText(8, 16, elided)
        painter.end()

        drag = QDrag(self)
        drag.setMimeData(mime)  # without it QDrag.exec() returns at once and nothing moves
        drag.setPixmap(pixmap)
        drag.setHotSpot(QPoint(10, 12))
        drag.exec(Qt.DropAction.MoveAction)
        self.drop_marker.hide()
        self.setState(QAbstractItemView.State.NoState)

    def mousePressEvent(self, event):
        self._row_press = None
        if event.button() == Qt.MouseButton.LeftButton and not (
                event.modifiers() & (Qt.KeyboardModifier.ControlModifier | Qt.KeyboardModifier.ShiftModifier)):
            pos = event.position().toPoint()
            item = self.itemAt(pos)
            if item is not None and self._is_row_draggable(item):
                self._row_press = (pos, item)
        super().mousePressEvent(event)  # plain click still selects the row

    def mouseMoveEvent(self, event):
        if self._row_press is not None and (event.buttons() & Qt.MouseButton.LeftButton):
            pos, item = self._row_press
            if (event.position().toPoint() - pos).manhattanLength() < QApplication.startDragDistance():
                return  # still a click: no rubber band
            self._row_press = None
            self.start_row_drag(item)
            return
        super().mouseMoveEvent(event)

    def mouseReleaseEvent(self, event):
        self._row_press = None
        super().mouseReleaseEvent(event)

    def _show_drop_marker(self, pos):
        item = self.itemAt(pos)
        if item is None:
            self.drop_marker.hide()
            return
        r = self.visualItemRect(item)
        y = r.top() if pos.y() < r.center().y() else r.bottom()
        self.drop_marker.setGeometry(0, y - 1, self.viewport().width(), 2)
        self.drop_marker.show()
        self.drop_marker.raise_()

    def _queue_drop_allowed(self, event) -> bool:
        is_child = (bytes(event.mimeData().data("application/x-dbibackend-drag-kind")) == b"child")
        parent_path_str = bytes(event.mimeData().data("application/x-dbibackend-drag-parent")).decode('utf-8', errors='ignore') if is_child else ""
        target_item = self.itemAt(event.position().toPoint())

        if is_child:
            if not target_item or not target_item.parent():
                return False
            tgt_parent_path = target_item.parent().data(5, FILE_PATH_ROLE) or ""
            if tgt_parent_path != parent_path_str:
                return False
            status_code = target_item.data(4, Qt.ItemDataRole.UserRole) or 0
            return status_code not in (1, 2)
        if target_item:
            top_item = target_item if target_item.parent() is None else target_item.parent()
            status_code = top_item.data(4, Qt.ItemDataRole.UserRole) or 0
            return status_code not in (1, 2)
        return True

    def dragMoveEvent(self, event):
        if event.mimeData().hasUrls():
            event.acceptProposedAction()
            return
        if not event.mimeData().hasFormat(ROW_DRAG_MIME):
            super().dragMoveEvent(event)
            return
        if self._queue_drop_allowed(event):
            event.acceptProposedAction()
            self._show_drop_marker(event.position().toPoint())
        else:
            event.ignore()
            self.drop_marker.hide()

    def dragLeaveEvent(self, event):
        self.drop_marker.hide()
        super().dragLeaveEvent(event)

    def dropEvent(self, event):
        self.drop_marker.hide()
        if event.mimeData().hasUrls():
            win = self.window()
            if hasattr(win, 'dropEvent'):
                win.dropEvent(event)
            return

        if not event.mimeData().hasFormat("application/x-dbibackend-drag-path"):
            super().dropEvent(event)
            return

        src_path_str = bytes(event.mimeData().data("application/x-dbibackend-drag-path")).decode('utf-8')
        is_child = (bytes(event.mimeData().data("application/x-dbibackend-drag-kind")) == b"child")

        target_item = self.itemAt(event.position().toPoint())
        fm = getattr(self.window(), 'file_manager', None) or self.file_manager
        if not fm or not hasattr(fm, 'queue'):
            return

        src_path = Path(src_path_str)
        tgt_path = None
        after = False

        if target_item:
            v_rect = self.visualItemRect(target_item)
            after = (event.position().toPoint().y() > v_rect.center().y())
            if is_child:
                if target_item.parent():
                    p_str = target_item.data(5, FILE_PATH_ROLE)
                    if p_str: tgt_path = Path(p_str)
            else:
                top_item = target_item if target_item.parent() is None else target_item.parent()
                p_str = top_item.data(5, FILE_PATH_ROLE)
                if p_str: tgt_path = Path(p_str)

        if fm.reorder_dragged_path(src_path, tgt_path, before=not after):
            event.acceptProposedAction()


class ProgressDelegate(QStyledItemDelegate):
    """Delegate to draw a continuous progress bar background across the entire row."""
    def __init__(self, tree_widget, parent=None):
        super().__init__(parent)
        self.tree_widget = tree_widget
        self.progress_data = {}
        self.skipped_files = set()
        self.progress_color = QColor(33, 150, 243, 50)
        self.skipped_color = QColor(128, 128, 128, 40) # Neutral gray background for skipped

        # Cached row width — paint() runs once per visible row per repaint, so
        # the per-column sum below was being recomputed N times for every
        # progress update. Cache it and invalidate on header changes.
        self._cached_total_width = None
        header = tree_widget.header()
        header.sectionResized.connect(self._invalidate_width_cache)
        header.sectionCountChanged.connect(lambda *_: self._invalidate_width_cache())

    def _invalidate_width_cache(self, *_):
        self._cached_total_width = None

    def _total_visible_width(self) -> int:
        if self._cached_total_width is None:
            tw = self.tree_widget
            self._cached_total_width = sum(
                tw.columnWidth(i)
                for i in range(tw.columnCount())
                if not tw.isColumnHidden(i)
            )
        return self._cached_total_width

    def set_progress(self, filename: str, progress: int): self.progress_data[filename] = max(0, min(100, progress))
    def mark_skipped(self, filename: str): self.skipped_files.add(filename)
    def clear_all(self): self.progress_data.clear(); self.skipped_files.clear()
    def set_theme_color(self, hex_color: str): c = QColor(hex_color); c.setAlpha(60); self.progress_color = c

    def initStyleOption(self, option, index):
        super().initStyleOption(option, index)
        label = index.data(LABEL_ROLE)
        if label:
            option.text = label
        if index.column() == 4 and (index.data(Qt.ItemDataRole.UserRole) or 0) == 0:
            item = self.tree_widget.itemFromIndex(index)
            fm = getattr(self.tree_widget, 'file_manager', None)
            if item and fm and not fm.is_item_checked(item):
                option.text = 'Not selected'

    def paint(self, painter, option, index):
        item = self.tree_widget.itemFromIndex(index)
        if item:
            filename = item.text(1)
            is_skipped = filename in self.skipped_files
            progress = self.progress_data.get(filename, 0)
            status_data = item.data(4, Qt.ItemDataRole.UserRole) or 0
            is_done = (status_data == 2)

            if is_skipped or (progress > 0) or is_done:
                painter.save()
                total_width = self._total_visible_width()
                
                if is_skipped:
                    fill_width = total_width
                    fill_color = self.skipped_color
                else:
                    fill_percent = 100.0 if is_done else progress
                    fill_width = int(total_width * (fill_percent / 100.0))
                    fill_color = self.progress_color
                    
                offset = self.tree_widget.header().offset()
                progress_rect = QRect(offset, option.rect.y(), fill_width, option.rect.height())
                painter.setClipRect(option.rect)
                painter.fillRect(progress_rect, QBrush(fill_color))
                painter.restore()
        super().paint(painter, option, index)


class AnimatedProgressBar(QProgressBar):
    """A progress bar that shows a moving gradient animation."""
    def __init__(self, parent=None):
        super().__init__(parent)
        self.animation_offset = 0.0
        self.bar_color = QColor("#4CAF50")
        self.is_animating = False

    def set_theme_color(self, hex_color):
        self.bar_color = QColor(hex_color)
        self.update()

    def step_animation(self):
        if self.value() >= 100 or self.value() <= 0: return
        self.animation_offset += 0.05
        if self.animation_offset > 1.0: self.animation_offset -= 1.0
        self.update()

    def paintEvent(self, event):
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        rect = self.rect()
        text_color = self.palette().text().color()
        bg_color = QColor("#252526") if text_color.lightness() > 128 else QColor("#e0e0e0")
        painter.fillRect(rect, bg_color)
        if self.maximum() > 0: ratio = self.value() / self.maximum()
        else: ratio = 0
        filled_width = int(rect.width() * ratio)
        if filled_width > 0:
            filled_rect = QRect(0, 0, filled_width, rect.height())
            gradient = QLinearGradient(0, 0, rect.width(), 0)
            c_base = self.bar_color
            c_light = self.bar_color.lighter(160)
            gradient.setColorAt(0, c_base)
            wave_center = self.animation_offset
            if 0 <= wave_center - 0.1 <= 1: gradient.setColorAt(wave_center - 0.1, c_base)
            if 0 <= wave_center <= 1:       gradient.setColorAt(wave_center, c_light)
            if 0 <= wave_center + 0.1 <= 1: gradient.setColorAt(wave_center + 0.1, c_base)
            gradient.setColorAt(1, c_base)
            painter.fillRect(filled_rect, QBrush(gradient))
        text = self.text()
        if self.isTextVisible() and text:
            painter.setPen(text_color)
            painter.drawText(rect, Qt.AlignmentFlag.AlignCenter, text)


class ModeSwitch(QWidget):
    """Segmented transfer mode selector."""

    modeChanged = pyqtSignal(str)

    MODES = ("usb", "http", "ftp", "sd")
    LABELS = ("USB", "HTTP", "FTP", "SD in PC")
    TOOLTIPS = (
        "Send games to the Switch over a USB cable",
        "Send games to the Switch over the network (HTTP)",
        "Send games to the Switch over the network (FTP)",
        "Install games straight onto the Switch SD card inserted in this PC. "
        "The console is not needed. Works with emuMMC.",
    )
    COLORS = {
        "usb": QColor("#4CAF50"),
        "http": QColor("#2196F3"),
        "ftp": QColor("#FFC107"),
        "sd": QColor("#9C27B0"),
    }

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Fixed)
        self.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        self.setMouseTracking(True)
        self._hover = -1
        self._mode_index = 0

    def _metrics(self):
        font = self.font()
        font.setBold(True)
        fm = QFontMetrics(font, self)
        short = max(fm.horizontalAdvance(text) for text in self.LABELS[:3]) + 20
        return short, fm.horizontalAdvance(self.LABELS[3]) + 20, fm.height() + 12

    def sizeHint(self):
        short, long, height = self._metrics()
        return QSize(3 * short + long, height)

    def segmentRect(self, index):
        short, long, _ = self._metrics()
        width = self.width() * short // (3 * short + long)
        left = index * width
        return QRect(left, 0, self.width() - left if index == 3 else width, self.height())

    def _segment_at(self, pos):
        return next((i for i in range(len(self.MODES)) if self.segmentRect(i).contains(pos)), -1)

    def mode(self) -> str:
        return self.MODES[self._mode_index]

    def setMode(self, mode: str):
        if mode not in self.MODES:
            return
        self.setModeIndex(self.MODES.index(mode))

    def setModeIndex(self, index: int):
        index = max(0, min(len(self.MODES) - 1, index))
        if index == self._mode_index:
            return
        self._mode_index = index
        self.update()
        self.modeChanged.emit(self.mode())

    def mousePressEvent(self, event):
        index = self._segment_at(event.pos())
        if event.button() == Qt.MouseButton.LeftButton and index >= 0:
            self.setModeIndex(index)
            event.accept()
        else:
            super().mousePressEvent(event)

    def mouseMoveEvent(self, event):
        self._hover = self._segment_at(event.pos())
        self.update()

    def leaveEvent(self, event):
        self._hover = -1
        self.update()

    def event(self, event):
        if event.type() == QEvent.Type.ToolTip:
            index = self._segment_at(event.pos())
            if index >= 0 and self.isEnabled():
                QToolTip.showText(event.globalPos(), self.TOOLTIPS[index], self, self.segmentRect(index))
            return True
        return super().event(event)

    def keyPressEvent(self, event):
        if event.key() in (Qt.Key.Key_Left, Qt.Key.Key_A):
            self.setModeIndex(self._mode_index - 1)
            event.accept()
            return
        if event.key() in (Qt.Key.Key_Right, Qt.Key.Key_D):
            self.setModeIndex(self._mode_index + 1)
            event.accept()
            return
        super().keyPressEvent(event)

    def paintEvent(self, event):
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)

        if not self.isEnabled():
            painter.setOpacity(0.5)
        text = self.palette().windowText().color()
        tint = QColor(text)
        tint.setAlpha(30)
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(tint)
        painter.drawRoundedRect(self.rect(), 7, 7)
        contrast = Qt.GlobalColor.white if self.mode() == "sd" else Qt.GlobalColor.black
        for i, label in enumerate(self.LABELS):
            rect = self.segmentRect(i).adjusted(2, 2, -2, -2)
            selected = i == self._mode_index
            if selected or (self.isEnabled() and i == self._hover):
                painter.setPen(Qt.PenStyle.NoPen)
                painter.setBrush(self.COLORS[self.mode()] if selected else tint)
                painter.drawRoundedRect(rect, 5, 5)
            font = self.font()
            font.setBold(selected)
            painter.setFont(font)
            painter.setPen(contrast if selected else text)
            painter.drawText(rect, Qt.AlignmentFlag.AlignCenter, label)
            if selected and self.hasFocus():
                painter.setBrush(Qt.BrushStyle.NoBrush)
                painter.setPen(QPen(contrast, 1, Qt.PenStyle.DashLine))
                painter.drawRoundedRect(rect.adjusted(2, 2, -2, -2), 3, 3)


class MissingFileDialog(QDialog):
    """Dialog shown when a file from a preset is missing"""
    IGNORE = 0
    REMOVE = 1
    UPDATE = 2
    CANCEL = 3

    def __init__(self, filename, filepath, parent=None):
        super().__init__(parent)
        self.setWindowTitle("File Not Found")
        self.setMinimumWidth(450)
        self.result_code = self.IGNORE
        self.apply_all = False

        layout = QVBoxLayout(self)

        msg = QLabel(f"<b>File not found:</b><br>{filename}<br><br><b>Path:</b><br>{filepath}")
        msg.setWordWrap(True)
        layout.addWidget(msg)

        layout.addSpacing(10)

        self.cb_apply_all = QCheckBox("Apply to all remaining missing files")
        layout.addWidget(self.cb_apply_all)

        layout.addSpacing(15)

        btn_layout = QHBoxLayout()

        btn_cancel = QPushButton("Cancel")
        btn_cancel.setToolTip("Cancel preset loading entirely")
        btn_cancel.clicked.connect(self.on_cancel)

        btn_ignore = QPushButton("Ignore")
        btn_ignore.setToolTip("Keep in list but disable")
        btn_ignore.clicked.connect(self.on_ignore)

        btn_remove = QPushButton("Remove")
        btn_remove.setToolTip("Remove from list")
        btn_remove.clicked.connect(self.on_remove)

        btn_update = QPushButton("Update Path")
        btn_update.setToolTip("Locate the file manually")
        btn_update.clicked.connect(self.on_update)

        btn_layout.addWidget(btn_cancel)
        btn_layout.addStretch()
        btn_layout.addWidget(btn_ignore)
        btn_layout.addWidget(btn_remove)
        btn_layout.addWidget(btn_update)

        layout.addLayout(btn_layout)

    def on_cancel(self):
        self.result_code = self.CANCEL
        self.apply_all = False
        self.accept()

    def on_ignore(self):
        self.result_code = self.IGNORE
        self.apply_all = self.cb_apply_all.isChecked()
        self.accept()

    def on_remove(self):
        self.result_code = self.REMOVE
        self.apply_all = self.cb_apply_all.isChecked()
        self.accept()

    def on_update(self):
        self.result_code = self.UPDATE
        self.apply_all = self.cb_apply_all.isChecked()
        self.accept()
