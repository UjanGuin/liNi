"""Compact organizer dialogs for choosing dates, clock times, and durations."""

from PyQt6.QtCore import QDate, QPoint, Qt
from PyQt6.QtWidgets import (
    QCalendarWidget, QDialog, QFrame, QHBoxLayout, QLabel, QPushButton, QToolButton, QVBoxLayout,
)

from step_desklet.win11.chat_style import action_icon


ORGANIZER_STYLE = """
    QWidget#OrganizerContent { background: transparent; }
    QWidget#OrganizerContent QLabel, QDialog#OrganizerPopup QLabel { color: #eeeaf8; }
    QWidget#OrganizerContent QLabel[muted="true"], QDialog#OrganizerPopup QLabel[muted="true"] { color: #a9a0b8; }
    QWidget#OrganizerContent QPushButton, QDialog#OrganizerPopup QPushButton,
    QWidget#OrganizerContent QToolButton, QDialog#OrganizerPopup QToolButton {
        background: transparent; color: #e4dcee; border: 1px solid transparent; border-radius: 8px; padding: 5px 8px;
    }
    QWidget#OrganizerContent QPushButton:hover, QWidget#OrganizerContent QToolButton:hover,
    QDialog#OrganizerPopup QToolButton:hover { background: #352c47; }
    QWidget#OrganizerContent QPushButton:focus, QWidget#OrganizerContent QToolButton:focus,
    QDialog#OrganizerPopup QPushButton:focus, QDialog#OrganizerPopup QToolButton:focus { border-color: #a58bc9; }
    QWidget#OrganizerContent QPushButton[primary="true"], QDialog#OrganizerPopup QPushButton[primary="true"] {
        background: #c9b4f0; color: #20162f; border: 1px solid #c9b4f0; font-weight: 600; padding: 6px 13px;
    }
    QWidget#OrganizerContent QPushButton[primary="true"]:hover, QDialog#OrganizerPopup QPushButton[primary="true"]:hover {
        background: #ddcef9;
    }
    QWidget#OrganizerContent QPushButton[primary="true"]:disabled { background: #332d41; color: #a49ab6; border-color: #433850; }
    QFrame#NoteShelf, QFrame#NoteSheet, QFrame#RatForm, QFrame#RatItem {
        background: #211c2d; border: 1px solid #3d324e; border-radius: 12px;
    }
    QFrame#NoteSheet { background: #251e32; }
    QWidget#OrganizerContent QToolButton#RatDelete:hover,
    QWidget#OrganizerContent QToolButton#RatDelete:focus { background: #583647; border-color: #a7718d; }
    QWidget#OrganizerContent QLineEdit {
        background: #1b1725; color: #eeeaf8; border: 1px solid #4a3e5a; border-radius: 8px; padding: 6px 8px;
    }
    QWidget#OrganizerContent QLineEdit:focus { border-color: #a58bc9; }
    QFrame#NoteSheet QLineEdit#NoteTitle {
        background: transparent; border: 1px solid transparent; font-size: 20px; font-weight: 650; padding: 3px 0;
    }
    QFrame#NoteSheet QPlainTextEdit { font-size: 14px; padding: 1px; color: #eeeaf8; background: transparent; border: none; }
    QWidget#OrganizerContent QPushButton#PickerField {
        background: #1b1725; border: 1px solid #4a3e5a; padding: 5px 9px; text-align: left;
    }
    QWidget#OrganizerContent QPushButton#PickerField:hover, QWidget#OrganizerContent QPushButton#PickerField:focus {
        border-color: #a58bc9;
    }
    QTabWidget#OrganizerContent::pane, QTabWidget#RatTabs::pane { border: none; }
    QWidget#OrganizerContent QTabBar::tab {
        background: #241d31; color: #bcb1cd; border: 1px solid #3d324e; border-radius: 8px;
        padding: 6px 10px; margin: 0 3px 5px 0;
    }
    QWidget#OrganizerContent QTabBar::tab:selected { background: #423253; color: #f2e8ff; border-color: #745b8e; }
    QWidget#OrganizerContent QListWidget, QWidget#OrganizerContent QScrollArea {
        background: transparent; border: none; outline: none;
    }
    QWidget#OrganizerContent QListWidget::item { padding: 6px 7px; border-radius: 7px; }
    QWidget#OrganizerContent QListWidget::item:selected { background: #423253; color: #f2e8ff; }
    QWidget#OrganizerContent QListWidget#RatAlerts::item {
        background: transparent; border: none; margin: 0; padding: 0;
    }
    QFrame#PopupPanel { background: #271f34; border: 1px solid #655177; border-radius: 15px; }
    QLabel#PopupTitle { font-size: 16px; font-weight: 650; }
    QDialog#OrganizerPopup QLabel#AlertTitle { font-size: 18px; font-weight: 650; }
    QLabel#ClockSeparator { color: #c9b4f0; font-size: 24px; }
    QDialog#OrganizerPopup QLabel#ClockDigit {
        background: #1a1425; color: #e9dafd; border: 1px solid #574469; border-radius: 9px;
        font-family: "Consolas"; font-size: 25px; font-weight: 700;
    }
    QDialog#OrganizerPopup QLabel#ClockDigit:hover, QDialog#OrganizerPopup QLabel#ClockDigit:focus { border-color: #c9b4f0; }
    QCalendarWidget { background: #271f34; color: #eeeaf8; }
    QCalendarWidget QWidget#qt_calendar_navigationbar { background: #30253e; border-radius: 7px; }
    QCalendarWidget QToolButton { color: #eeeaf8; }
    QCalendarWidget QAbstractItemView {
        background: #211a2d; alternate-background-color: #2a2037; color: #eeeaf8;
        selection-background-color: #c9b4f0; selection-color: #20162f;
    }
    QCalendarWidget QMenu { background: #30253e; color: #eeeaf8; selection-background-color: #654d7a; }
    QCalendarWidget QSpinBox { background: #211a2d; color: #eeeaf8; }
"""


def icon_button(icon, name):
    button = QToolButton()
    button.setIcon(action_icon(icon))
    button.setAccessibleName(name)
    button.setToolTip(name)
    button.setCursor(Qt.CursorShape.PointingHandCursor)
    return button


def primary_button(text):
    button = QPushButton(text)
    button.setProperty("primary", True)
    button.setAutoDefault(False)
    button.setCursor(Qt.CursorShape.PointingHandCursor)
    return button


class CompactDialog(QDialog):
    def __init__(self, title, parent=None, *, width=300, stay_on_top=False):
        flags = Qt.WindowType.Dialog | Qt.WindowType.FramelessWindowHint
        if stay_on_top:
            flags |= Qt.WindowType.WindowStaysOnTopHint
        super().__init__(parent.window() if parent else None, flags)
        self.setObjectName("OrganizerPopup")
        self.setWindowTitle(title)
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground)
        self.setStyleSheet(ORGANIZER_STYLE)
        self.setFixedWidth(width)
        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)
        panel = QFrame()
        panel.setObjectName("PopupPanel")
        outer.addWidget(panel)
        self.content = QVBoxLayout(panel)
        self.content.setContentsMargins(14, 12, 14, 13)
        self.content.setSpacing(9)
        header = QHBoxLayout()
        heading = QLabel(title)
        heading.setObjectName("PopupTitle")
        header.addWidget(heading, 1)
        close = icon_button("cancel", "Close")
        close.clicked.connect(self.reject)
        header.addWidget(close)
        self.content.addLayout(header)

    def exec_near(self, anchor):
        self.adjustSize()
        available = anchor.screen().availableGeometry()
        below = anchor.mapToGlobal(QPoint(0, anchor.height() + 5))
        above = anchor.mapToGlobal(QPoint(0, -self.height() - 5))
        x = max(available.left(), min(below.x(), available.right() - self.width() + 1))
        y = below.y() if below.y() + self.height() <= available.bottom() + 1 else above.y()
        self.move(x, max(available.top(), y))
        return self.exec()


class ClockDigit(QLabel):
    def __init__(self, unit, maximum, value):
        super().__init__()
        self.setObjectName("ClockDigit")
        self.setAccessibleName(unit)
        self._maximum = maximum
        self._wheel_delta = 0
        self.setTextInteractionFlags(Qt.TextInteractionFlag.NoTextInteraction)
        self.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        self.setCursor(Qt.CursorShape.SizeVerCursor)
        self.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.setFixedSize(76 if maximum > 99 else 59, 42)
        self.setValue(value)

    def maximum(self):
        return self._maximum

    def value(self):
        return self._value

    def setValue(self, value):
        self._value = min(self._maximum, max(0, value))
        self.setText(f"{self._value:02d}")
        self.setAccessibleDescription(self.text())

    def step(self, amount):
        self.setValue((self.value() + amount) % (self._maximum + 1))

    def wheelEvent(self, event):
        delta = event.angleDelta().y()
        if not delta:
            event.ignore()
            return
        self._wheel_delta += delta
        steps = abs(self._wheel_delta) // 120
        if steps:
            if self._wheel_delta < 0:
                steps = -steps
            self._wheel_delta -= steps * 120
            self.step(steps)
        event.accept()

    def keyPressEvent(self, event):
        if event.key() in (Qt.Key.Key_Up, Qt.Key.Key_Down):
            self.step(1 if event.key() == Qt.Key.Key_Up else -1)
            event.accept()
            return
        super().keyPressEvent(event)


class ClockDialog(CompactDialog):
    def __init__(self, anchor, values, *, duration=False):
        super().__init__("Timer duration" if duration else "Choose time", anchor)
        row = QHBoxLayout()
        row.setSpacing(5)
        row.setAlignment(Qt.AlignmentFlag.AlignHCenter)
        fields = (("Hours", 8760), ("Minutes", 59), ("Seconds", 59)) if duration else (("Hours", 23), ("Minutes", 59))
        self.digits = []
        for index, ((unit, maximum), value) in enumerate(zip(fields, values)):
            if index:
                colon = QLabel(":")
                colon.setObjectName("ClockSeparator")
                row.addWidget(colon)
            column = QVBoxLayout()
            column.setSpacing(1)
            digit = ClockDigit(unit, maximum, value)
            increase = icon_button("chevron-up", f"Increase {unit.lower()}")
            decrease = icon_button("chevron", f"Decrease {unit.lower()}")
            increase.clicked.connect(lambda _checked, field=digit: field.step(1))
            decrease.clicked.connect(lambda _checked, field=digit: field.step(-1))
            for widget in (increase, digit, decrease):
                column.addWidget(widget, alignment=Qt.AlignmentFlag.AlignHCenter)
            label = QLabel(unit)
            label.setProperty("muted", True)
            column.addWidget(label, alignment=Qt.AlignmentFlag.AlignHCenter)
            row.addLayout(column)
            self.digits.append(digit)
        self.content.addLayout(row)
        done = primary_button("Done")
        done.clicked.connect(self.accept)
        done.setDefault(True)
        self.content.addWidget(done, alignment=Qt.AlignmentFlag.AlignHCenter)
        done.setFocus()

    def values(self):
        return tuple(digit.value() for digit in self.digits)


class CalendarDialog(CompactDialog):
    def __init__(self, anchor, selected):
        super().__init__("Choose date", anchor, width=318)
        self.calendar = QCalendarWidget()
        self.calendar.setAccessibleName("Choose a date")
        self.calendar.setVerticalHeaderFormat(QCalendarWidget.VerticalHeaderFormat.NoVerticalHeader)
        today = QDate.currentDate()
        self.calendar.setDateRange(today, today.addDays(365))
        self.calendar.setSelectedDate(selected)
        self.calendar.clicked.connect(self.accept)
        self.calendar.activated.connect(self.accept)
        self.content.addWidget(self.calendar)
        self.calendar.setFocus()
