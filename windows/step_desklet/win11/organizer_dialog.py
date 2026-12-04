"""Notes and RAT shared by the Chats sidebar and the tray window."""

import math
import sqlite3
import time
from datetime import datetime

from PyQt6.QtCore import QDateTime, QEvent, QRect, QSignalBlocker, QSize, QTime, QTimer, Qt
from PyQt6.QtGui import QColor
from PyQt6.QtWidgets import (
    QApplication, QDialog, QFrame, QGraphicsOpacityEffect, QHBoxLayout, QLabel, QLineEdit, QListWidget,
    QListWidgetItem, QPlainTextEdit, QPushButton, QSizePolicy, QStyle, QStyledItemDelegate, QTabWidget,
    QVBoxLayout, QWidget,
)

from step_desklet.core.organizer import REMINDER_KINDS, OrganizerStore, format_due
from step_desklet.win11.branding import zylo_app_icon
from step_desklet.win11.chat_style import action_icon
from step_desklet.win11.organizer_pickers import (
    ORGANIZER_STYLE, CalendarDialog, ClockDialog, icon_button, primary_button,
)
from step_desklet.win11.request_process import DeskletRequest

_ITEM_ID = Qt.ItemDataRole.UserRole
SECTIONS = ("Notes", "RAT")
_ALERT_TABS = ("Reminders", "Alarms", "Timers")


def _label(text="", *, muted=False, bold=False):
    label = QLabel(text)
    label.setTextFormat(Qt.TextFormat.PlainText)
    if muted:
        label.setProperty("muted", True)
    if bold:
        font = label.font()
        font.setBold(True)
        label.setFont(font)
    return label


def _frame(name, *, margins=(10, 9, 10, 9), spacing=7):
    frame = QFrame()
    frame.setObjectName(name)
    layout = QVBoxLayout(frame)
    layout.setContentsMargins(*margins)
    layout.setSpacing(spacing)
    return frame, layout


class NoteListDelegate(QStyledItemDelegate):
    def sizeHint(self, option, index):
        return QSize(96, 65)

    def paint(self, painter, option, index):
        painter.save()
        bounds = option.rect.adjusted(2, 2, -2, -2)
        painter.setClipRect(option.rect)
        if option.state & (QStyle.StateFlag.State_Selected | QStyle.StateFlag.State_MouseOver):
            selected = bool(option.state & QStyle.StateFlag.State_Selected)
            painter.setPen(Qt.PenStyle.NoPen)
            painter.setBrush(QColor("#433354" if selected else "#2c2338"))
            painter.drawRoundedRect(bounds, 8, 8)
        title, _, body = index.data(_ITEM_ID + 1).partition("\n")
        date = index.data(_ITEM_ID + 2)
        for text, top, color, bold in (
            (title, 4, "#efe7fa", True), (" ".join(body.split()), 23, "#bbb0ca", False),
            (date, 40 if body.strip() else 25, "#a99bb9", False),
        ):
            font = option.font
            font.setBold(bold)
            painter.setFont(font)
            painter.setPen(QColor(color))
            line = QRect(bounds.left() + 8, bounds.top() + top, max(0, bounds.width() - 16), 19)
            shown = painter.fontMetrics().elidedText(text, Qt.TextElideMode.ElideRight, line.width())
            painter.drawText(line, Qt.AlignmentFlag.AlignVCenter, shown)
        painter.restore()


class NotesPage(QWidget):
    def __init__(self, store):
        super().__init__()
        self.store = store
        self.note_id = None
        self.saved_text = ""
        self.loaded = False
        layout = QHBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(8)

        shelf, shelf_layout = _frame("NoteShelf", margins=(7, 8, 7, 7))
        shelf.setMinimumWidth(115)
        shelf.setMaximumWidth(234)
        shelf_header = QHBoxLayout()
        shelf_header.setContentsMargins(3, 0, 1, 0)
        shelf_header.addWidget(_label("All notes", bold=True), 1)
        create = icon_button("new", "New note")
        create.clicked.connect(self._new_note)
        shelf_header.addWidget(create)
        shelf_layout.addLayout(shelf_header)
        self.notes = QListWidget()
        self.notes.setAccessibleName("Saved notes")
        self.notes.setMouseTracking(True)
        self.notes.setItemDelegate(NoteListDelegate(self.notes))
        self.notes.setUniformItemSizes(True)
        self.notes.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.notes.currentItemChanged.connect(self._select_note)
        self.empty = _label("No notes yet", muted=True)
        shelf_layout.addWidget(self.empty)
        shelf_layout.addWidget(self.notes, 1)
        layout.addWidget(shelf, 2)

        sheet, editor = _frame("NoteSheet", margins=(12, 8, 12, 10), spacing=6)
        toolbar = QHBoxLayout()
        toolbar.setSpacing(3)
        self.note_status = _label(muted=True)
        self.note_status.setWordWrap(True)
        toolbar.addWidget(self.note_status, 1)
        self.copy = icon_button("copy", "Copy note")
        self.copy.clicked.connect(self._copy)
        self.remove = icon_button("trash", "Delete note")
        self.remove.clicked.connect(self._delete_note)
        self.save = primary_button("Save")
        self.save.setToolTip("Ctrl+Enter")
        self.save.clicked.connect(self._save_note)
        for action in (self.copy, self.remove, self.save):
            toolbar.addWidget(action)
        editor.addLayout(toolbar)
        divider = QFrame()
        divider.setFixedHeight(1)
        divider.setStyleSheet("background: #473954;")
        editor.addWidget(divider)
        self.title = QLineEdit()
        self.title.setObjectName("NoteTitle")
        self.title.setAccessibleName("Note title")
        self.title.setPlaceholderText("Title")
        self.title.textChanged.connect(self._sync_actions)
        editor.addWidget(self.title)
        self.draft = QPlainTextEdit()
        self.draft.setAccessibleName("Note text")
        self.draft.setPlaceholderText("Capture a thought…")
        self.draft.textChanged.connect(self._sync_actions)
        editor.addWidget(self.draft, 1)
        self.title.installEventFilter(self)
        self.draft.installEventFilter(self)
        layout.addWidget(sheet, 5)
        self._sync_actions()

    def eventFilter(self, widget, event):
        if (
            widget in (self.title, self.draft)
            and event.type() == QEvent.Type.KeyPress
            and event.key() in (Qt.Key.Key_Return, Qt.Key.Key_Enter)
            and event.modifiers() & Qt.KeyboardModifier.ControlModifier
        ):
            self._save_note()
            return True
        return super().eventFilter(widget, event)

    def showEvent(self, event):
        super().showEvent(event)
        self._refresh_notes()
        if not self.loaded:
            self.loaded = True
            if item := self.notes.item(0):
                self.notes.setCurrentItem(item)
            else:
                self.draft.setFocus()

    def _text(self):
        return "\n".join(part for part in (self.title.text().strip(), self.draft.toPlainText().strip()) if part)

    def _sync_actions(self):
        text = self._text()
        self.save.setEnabled(bool(text) and text != self.saved_text)
        self.copy.setEnabled(bool(text))
        self.remove.setEnabled(self.note_id is not None)

    def _persist(self):
        text = self._text()
        if not text or text == self.saved_text:
            return True
        try:
            self.note_id = self.store.save_note(text, self.note_id)
        except (ValueError, OSError, sqlite3.Error) as error:
            self.note_status.setText(str(error))
            return False
        self.saved_text = text
        self._sync_actions()
        self.note_status.setText("Saved")
        return True

    def _save_note(self):
        if self._persist():
            self._refresh_notes()

    def _copy(self):
        QApplication.clipboard().setText(self._text())
        self.note_status.setText("Copied")

    def _load_note(self, item):
        self.note_id = item.data(_ITEM_ID) if item else None
        self.saved_text = item.data(_ITEM_ID + 1) if item else ""
        title, _, body = self.saved_text.partition("\n")
        self.title.setText(title)
        self.draft.setPlainText(body)
        self.note_status.clear()
        self._sync_actions()

    def _select_note(self, item, previous):
        if item is None or item.data(_ITEM_ID) == self.note_id:
            return
        if not self._persist():
            with QSignalBlocker(self.notes):
                self.notes.setCurrentItem(previous)
            return
        self._load_note(item)
        self._refresh_notes()

    def _new_note(self):
        if self._persist():
            self._load_note(None)
            self._refresh_notes()
            self.title.setFocus()

    def _delete_note(self):
        try:
            self.store.delete_note(self.note_id)
        except (OSError, sqlite3.Error) as error:
            self.note_status.setText(str(error))
            return
        self._load_note(None)
        self._refresh_notes()
        if item := self.notes.item(0):
            self.notes.setCurrentItem(item)
        self.note_status.setText("Deleted")

    def _refresh_notes(self):
        try:
            rows = self.store.notes(with_dates=True)
        except (OSError, sqlite3.Error) as error:
            self.note_status.setText(str(error))
            return
        self.empty.setVisible(not rows)
        position = self.notes.verticalScrollBar().value()
        with QSignalBlocker(self.notes):
            self.notes.clear()
            for note_id, text, updated in rows:
                title = text.partition("\n")[0]
                item = QListWidgetItem(title, self.notes)
                item.setData(_ITEM_ID, note_id)
                item.setData(_ITEM_ID + 1, text)
                item.setData(_ITEM_ID + 2, datetime.fromtimestamp(updated).strftime("%d %b %Y"))
                if note_id == self.note_id:
                    self.notes.setCurrentItem(item)
        self.notes.verticalScrollBar().setValue(position)


class AlertRow(QFrame):
    def __init__(self, alert, delete):
        super().__init__()
        self.setObjectName("RatItem")
        self.alert = alert
        layout = QHBoxLayout(self)
        layout.setContentsMargins(12, 7, 8, 7)
        title = _label(alert.label, bold=True)
        title.setToolTip(alert.label)
        title.setMinimumWidth(0)
        title.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        layout.addWidget(title, 1)
        self.timing = _label(muted=True)
        layout.addWidget(self.timing)
        self.trash = icon_button("trash", f"Delete {alert.kind.lower()}")
        self.trash.setObjectName("RatDelete")
        self.trash.setIconSize(QSize(26, 26))
        self.trash.setFixedSize(44, 44)
        self.trash.installEventFilter(self)
        self.trash.clicked.connect(lambda: delete(alert.id))
        self.delete_visibility = QGraphicsOpacityEffect(self.trash, opacity=0.0)
        self.trash.setGraphicsEffect(self.delete_visibility)
        layout.addWidget(self.trash, alignment=Qt.AlignmentFlag.AlignVCenter)
        self.refresh(time.time())

    def refresh(self, now):
        if self.alert.kind == "Timer":
            hours, seconds = divmod(max(0, math.ceil(self.alert.due - now)), 3600)
            minutes, seconds = divmod(seconds, 60)
            shown = f"{hours:02d}:{minutes:02d}:{seconds:02d}"
        else:
            shown = format_due(self.alert.due)
        self.timing.setText(shown)

    def enterEvent(self, event):
        self.delete_visibility.setOpacity(1)
        super().enterEvent(event)

    def leaveEvent(self, event):
        self.delete_visibility.setOpacity(float(self.trash.hasFocus()))
        super().leaveEvent(event)

    def eventFilter(self, widget, event):
        if widget is self.trash and event.type() in (QEvent.Type.FocusIn, QEvent.Type.FocusOut):
            self.delete_visibility.setOpacity(float(event.type() == QEvent.Type.FocusIn or self.underMouse()))
        return super().eventFilter(widget, event)


def _picker_field(icon, name):
    button = QPushButton(action_icon(icon), "")
    button.setObjectName("PickerField")
    button.setAccessibleName(name)
    button.setAutoDefault(False)
    button.setCursor(Qt.CursorShape.PointingHandCursor)
    return button


class AlertPage(QWidget):
    def __init__(self, store, kind):
        super().__init__()
        self.store = store
        self.kind = kind
        self.request = None
        initial_when = QDateTime.currentDateTime().addSecs(300)
        self.date, self.clock = initial_when.date(), initial_when.time()
        self.duration = (0, 10, 0)
        self.has_chosen_date = self.has_chosen_time = False
        self.rows = []
        self._listed_reminders = []
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(9)
        card, fields = _frame("RatForm")
        choices = QHBoxLayout()
        if kind == "Timer":
            self.duration_field = _picker_field("timer", "Timer duration")
            self.duration_field.clicked.connect(self._pick_duration)
            choices.addLayout(self._field("Duration", self.duration_field))
        else:
            self.date_field = _picker_field("calendar", f"{kind} date")
            self.date_field.clicked.connect(self._pick_date)
            choices.addLayout(self._field("Date", self.date_field))
            self.clock_field = _picker_field("alarm", f"{kind} time")
            self.clock_field.clicked.connect(self._pick_time)
            choices.addLayout(self._field("Time", self.clock_field))
        self._update_fields()
        choices.addStretch()
        fields.addLayout(choices)

        actions = QHBoxLayout()
        self.label = QLineEdit(maxLength=240)
        self.label.setAccessibleName("Alert label")
        self.label.setPlaceholderText("Label (optional)")
        actions.addWidget(self.label, 1)
        self.add_reminder = primary_button("Start timer" if kind == "Timer" else f"Set {kind.lower()}")
        self.add_reminder.clicked.connect(self._schedule)
        actions.addWidget(self.add_reminder)
        fields.addLayout(actions)
        card.setMaximumWidth(650)
        layout.addWidget(card)
        self.reminder_status = _label(muted=True)
        self.reminder_status.setWordWrap(True)
        self.reminder_status.hide()
        layout.addWidget(self.reminder_status)
        self.reminders = QListWidget()
        self.reminders.setObjectName("RatAlerts")
        self.reminders.setAccessibleName(f"Active {kind.lower()}s")
        self.reminders.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.reminders.setSpacing(2)
        self.reminders.setMaximumWidth(650)
        layout.addWidget(self.reminders, 1)
        self.empty = _label(f"No active {kind.lower()}s", muted=True)
        layout.addWidget(self.empty)
        layout.addStretch(0)
        self.refresh_timer = QTimer(self, interval=1000 if kind == "Timer" else 4000)
        self.refresh_timer.timeout.connect(self._refresh_reminders)

    @staticmethod
    def _field(title, button):
        layout = QVBoxLayout()
        layout.setSpacing(3)
        layout.addWidget(_label(title, muted=True))
        layout.addWidget(button)
        return layout

    def showEvent(self, event):
        super().showEvent(event)
        self._refresh_defaults()
        self._refresh_reminders()
        self.refresh_timer.start()

    def hideEvent(self, event):
        self.refresh_timer.stop()
        super().hideEvent(event)

    def _refresh_defaults(self):
        if self.kind == "Timer":
            return
        current = QDateTime.currentDateTime().addSecs(300)
        if not self.has_chosen_date:
            self.date = current.date()
        if not self.has_chosen_time:
            self.clock = current.time()
        self._update_fields()

    def _update_fields(self):
        if self.kind == "Timer":
            self.duration_field.setText(":".join(f"{value:02d}" for value in self.duration))
        else:
            self.date_field.setText(self.date.toString("ddd, dd MMM"))
            self.clock_field.setText(self.clock.toString("HH:mm"))

    def _pick_duration(self):
        dialog = ClockDialog(self.duration_field, self.duration, duration=True)
        if dialog.exec_near(self.duration_field) == QDialog.DialogCode.Accepted:
            self.duration = dialog.values()
            self._update_fields()

    def _pick_date(self):
        self._refresh_defaults()
        dialog = CalendarDialog(self.date_field, self.date)
        if dialog.exec_near(self.date_field) == QDialog.DialogCode.Accepted:
            self.date = dialog.calendar.selectedDate()
            self.has_chosen_date = True
            self._update_fields()

    def _pick_time(self):
        self._refresh_defaults()
        dialog = ClockDialog(self.clock_field, (self.clock.hour(), self.clock.minute()))
        if dialog.exec_near(self.clock_field) == QDialog.DialogCode.Accepted:
            self.clock = QTime(*dialog.values())
            self.has_chosen_time = True
            self._update_fields()

    def _refresh_reminders(self):
        try:
            reminders = [item for item in self.store.reminders() if item.kind == self.kind]
        except (OSError, sqlite3.Error) as error:
            self._status(str(error))
            return
        self.empty.setVisible(not reminders)
        self.reminders.setVisible(bool(reminders))
        if reminders != self._listed_reminders:
            self._listed_reminders = reminders
            self.reminders.clear()
            self.rows = []
            for alert in reminders:
                row = AlertRow(alert, self._cancel)
                item = QListWidgetItem(self.reminders)
                item.setData(_ITEM_ID, alert.id)
                item.setData(Qt.ItemDataRole.AccessibleTextRole, f"{alert.label}, {format_due(alert.due)}")
                item.setSizeHint(QSize(0, row.sizeHint().height()))
                self.reminders.setItemWidget(item, row)
                self.rows.append(row)
            self._sync_buttons()
        if self.kind == "Timer":
            now = time.time()
            for row in self.rows:
                row.refresh(now)

    def _status(self, text):
        self.reminder_status.setText(text)
        self.reminder_status.setVisible(bool(text))

    def _sync_buttons(self):
        available = self.request is None
        self.add_reminder.setEnabled(available)
        for row in self.rows:
            row.trash.setEnabled(available)

    def _schedule(self):
        self._refresh_defaults()
        if self.kind == "Timer":
            hours, minutes, seconds = self.duration
            timing = f"{hours}h {minutes}m {seconds}s"
        else:
            timing = self.date.toString(Qt.DateFormat.ISODate) + " at " + self.clock.toString("HH:mm")
        label = self.label.text().strip()
        command = "remind" if self.kind == "Reminder" else self.kind.lower()
        prompt = f"/{command} {timing}" + (f" named {label}" if label else "")
        self._start_request({"prompt": prompt}, "Scheduling…")

    def _cancel(self, reminder_id):
        self._start_request({"cancel_reminder": reminder_id}, "Deleting…")

    def _start_request(self, payload, status):
        if self.request is not None:
            return
        request = self.request = DeskletRequest(self)
        request.outcome.connect(self._finished)
        self._sync_buttons()
        self._status(status)
        request.start_request({"operation": "organizer", **payload})

    def _finished(self, event, text):
        self.request = None
        self._status("" if event == "cancelled" else text)
        self._refresh_reminders()
        self._sync_buttons()


class OrganizerPanel(QTabWidget):
    def __init__(self, parent=None):
        super().__init__(parent)
        self.setObjectName("OrganizerContent")
        self.setStyleSheet(ORGANIZER_STYLE)
        store = OrganizerStore()
        self.addTab(NotesPage(store), SECTIONS[0])
        self.rat = QTabWidget()
        self.rat.setObjectName("RatTabs")
        self.rat.setAccessibleName("Reminders, alarms, and timers")
        for kind, title in zip(REMINDER_KINDS, _ALERT_TABS):
            self.rat.addTab(AlertPage(store, kind), title)
        self.addTab(self.rat, SECTIONS[1])

    def shutdown(self):
        for index in range(self.rat.count()):
            if request := self.rat.widget(index).request:
                request.cancel()


class OrganizerDialog(QDialog):
    def __init__(self):
        super().__init__()
        self.setWindowTitle("liNi Notes & RAT")
        self.setWindowIcon(zylo_app_icon())
        self.resize(620, 390)
        self.setStyleSheet("QDialog { background: #1c1727; }")
        self.panel = OrganizerPanel(self)
        QVBoxLayout(self).addWidget(self.panel)

    def shutdown(self):
        self.panel.shutdown()
        self.close()
