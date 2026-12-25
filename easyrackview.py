import sys
import subprocess
import math
import xml.etree.ElementTree as ET
import os
import socket # For checking connections using a telnet-like approach
import ctypes # This and the next line are for launching protocol apps that require admin rights
from ctypes import wintypes
from PyQt5.QtCore import QCoreApplication, QTranslator #, QLocale # For supporting translation into other languages

from PyQt5.QtWidgets import *
from PyQt5.QtGui import *
from PyQt5.QtCore import *
from PyQt5 import sip

# ------------------ GEOMETRY CONSTANTS ------------------
RACK_WIDTH_MAX = 70      # maximum rack height in units
UNIT_PX = 14             # height of one unit in pixels
RACK_WIDTH = 220         # rack width in pixels
RACK_COLUMN_STEP = 280   # step between racks (includes the rack itself and the gap to the next one)
RACK_LEFT_MARGIN = 20    # margin from the edge to the first rack in pixels
RACK_TOP_Y = 20          # top margin to the rack in pixels


def resource_path(relative_path):
    # Returns the absolute path to a resource — works both from sources and from an exe (--onefile)
    if hasattr(sys, "_MEIPASS"):
        base_path = sys._MEIPASS
    else:
        base_path = os.path.abspath(".")
    return os.path.join(base_path, relative_path)

def _resolve_port(proto, port, default_ports):
    # default_ports - what the user entered in ProtocolDialog (proto -> int). If the port is not set either in the device properties or in the protocol table — return None and no endpoint is created for this interface
    port = (port or "").strip()
    if port:
        try:
            p = int(port)
            if 0 < p < 65536:
                return p
        except (TypeError, ValueError):
            pass
    return (default_ports or {}).get(proto)

def _make_protocol_combo(protocols, current=None):
    # Creates a QComboBox from the current list of protocols. The list may be empty — then the combobox will also be empty (the user cannot select a protocol until they add one in Settings → Protocols)
    # If 'current' is not in the list (e.g., a protocol from an old XML has already been removed from the settings), it is still added — so that setCurrentText correctly displays the current value and data is not "lost" on save
    items = list(protocols or [])
    if current and current not in items:
        items.append(current)

    cb = QComboBox()
    if items:
        cb.addItems(items)
    if current:
        cb.setCurrentText(current)
    return cb


# ------------------ LAUNCHING PROCESSES WITH ADMINISTRATOR RIGHTS ------------------

_shell32 = ctypes.WinDLL('shell32', use_last_error=True)
_ShellExecuteW = _shell32.ShellExecuteW
_ShellExecuteW.argtypes = [
    wintypes.HWND, wintypes.LPCWSTR, wintypes.LPCWSTR,
    wintypes.LPCWSTR, wintypes.LPCWSTR, wintypes.INT
]
_ShellExecuteW.restype = wintypes.HINSTANCE

def _run_elevated(file_path, arguments=""):
    # Launches a process requesting administrator rights (UAC)
    result = _ShellExecuteW(None, "runas", file_path, arguments, None, 1)
    # A return code > 32 means success
    code = int(result) if result else 0
    if result <= 32:
        err = ctypes.get_last_error()
        # The error code can be obtained via ctypes.get_last_error()
        raise OSError(
            QCoreApplication.translate(
                "MainWindow", "Failed to start process (code {0}, GetLastError={1})"
            ).format(code, err)
        )


# ------------------ MODELS ------------------

class Device:
    def __init__(self, name, position, size, comment=""):
        self.rack_name = ""
        self.name = name
        self.position = position    # Defaults to the first unit, counting from the bottom
        self.size = size            # Defaults to occupying one unit
        self.lan_ports = []
        self.san_ports = []
        self.interfaces = []        # [(name, proto, ip, port)]
        self.comment = comment
        self.ip_port_status = {}    # (ip, port_int) -> True/False


class Rack:
    def __init__(self, name, location, size, comment=""):
        self.name = name
        self.location = location
        self.size = size
        self.devices = []
        self.comment = comment


class Connection:
    def __init__(self, s1, s2, conn_type="LAN", port1="", port2=""):
        self.s1 = s1
        self.s2 = s2
        self.conn_type = conn_type
        self.port1 = port1
        self.port2 = port2

# ------------------ RACK LABEL (CLICKABLE) ------------------
# Clickable rack label with a context menu
class RackNameItem(QGraphicsTextItem):
    def __init__(self, rack, app):
        super().__init__(rack.name)
        self.rack = rack
        self.app = app

        # A "hand" cursor so the user understands the item is clickable
        self.setCursor(Qt.PointingHandCursor)

        # Accept only the right button
        self.setAcceptedMouseButtons(Qt.RightButton)

    # Rack menu
    def contextMenuEvent(self, event):
        menu = QMenu()
        act_add = menu.addAction(QCoreApplication.translate("RackNameItem", "Add device..."))
        act_add.triggered.connect(lambda: self.app.add_device_to_rack(self.rack))
        act_edit = menu.addAction(QCoreApplication.translate("RackNameItem", "Edit rack..."))
        act_edit.triggered.connect(lambda: self.app.edit_rack(self.rack))
        act_del = menu.addAction(QCoreApplication.translate("RackNameItem", "Delete rack..."))
        act_del.triggered.connect(lambda: self.app.delete_rack(self.rack))

        menu.exec_(event.screenPos())
        event.accept()


# ------------------ RACK DIALOG ------------------

class RackDialog(QDialog):
    def __init__(self, rack=None, parent=None):
        super().__init__(parent)
        self.setWindowTitle(QCoreApplication.translate("MainWindow", "Rack"))
        self.rack = rack

        layout = QVBoxLayout(self)
        form = QFormLayout()

        self.name = QLineEdit()
        self.location = QLineEdit()
        self.size = QSpinBox()
        # Range from 1 to 70 (maximum rack height divided by one unit in pixels)
        self.size.setRange(1, RACK_WIDTH_MAX)
        # Default value
        self.size.setValue(42)
        self.comment = QLineEdit()

        form.addRow(QCoreApplication.translate("RackDialog", "Rack name") + ":", self.name)
        form.addRow(QCoreApplication.translate("RackDialog", "Location") + ":", self.location)
        form.addRow(QCoreApplication.translate("MainWindow", "Size (U)") + ":", self.size)
        form.addRow(QCoreApplication.translate("MainWindow", "Comment") + ":", self.comment)
        layout.addLayout(form)

        buttons = QDialogButtonBox(QDialogButtonBox.Ok | QDialogButtonBox.Cancel)
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons)

        # The OK button is disabled until the rack name is filled in
        self.ok_button = buttons.button(QDialogButtonBox.Ok)
        self.name.textChanged.connect(self._validate)

        if rack:
            self.name.setText(rack.name)
            self.location.setText(rack.location)
            self.size.setValue(rack.size)
            self.comment.setText(rack.comment)

        # Validation of filled fields, but the function does not check name uniqueness
        self._validate()

    def _validate(self):
        # The OK button is active only if the name is non-empty (ignoring spaces)
        ok = bool(self.name.text().strip())
        self.ok_button.setEnabled(ok)
        # Highlight the field if it is empty
        if ok:
            self.name.setStyleSheet("")
        else:
            self.name.setStyleSheet("border: 1px solid red;")

    def get_data(self):
        # On edit, update the existing object so that references to its devices are not lost
        if self.rack is not None:
            self.rack.name = self.name.text()
            self.rack.location = self.location.text()
            self.rack.size = self.size.value()
            self.rack.comment = self.comment.text()
            return self.rack
        return Rack(self.name.text(), self.location.text(), self.size.value(), self.comment.text())


# Class: "QTableWidget with manual drag & drop of rows. For correct operation even when QComboBox and other widgets are in cells
class ReorderableTableWidget(QTableWidget):
    def __init__(self, *args, protocols=None, **kwargs):
        super().__init__(*args, **kwargs)
        # Empty list by default - protocols are set by MainWindow
        self.protocols = list(protocols or [])

        self.setSelectionBehavior(QAbstractItemView.SelectRows)
        self.setSelectionMode(QAbstractItemView.SingleSelection)
        # Disable Qt's built-in drag&drop — it conflicts with cell widgets
        self.setDragEnabled(False)
        self.setAcceptDrops(False)
        self.horizontalHeader().setStretchLastSection(True)
        # Fixed row height in the table, 28 pixels
        self.verticalHeader().setDefaultSectionSize(28)

        # Manual drag state
        self._press_row = -1
        self._press_pos = None
        self._snapshot = None
        self._dragging = False
        self._drop_target = -1

    # Fit the height of any cellWidget to the row, i.e. 28 pixels
    def setCellWidget(self, row, column, widget):
        super().setCellWidget(row, column, widget)
        if widget is not None:
            widget.setFixedHeight(28)

    # ---------- manual drag ----------
    def mousePressEvent(self, event):
        if event.button() == Qt.LeftButton:
            row = self.rowAt(event.pos().y())
            self._press_row = row
            self._press_pos = event.pos()
            self._snapshot = self._read_row(row) if row >= 0 else None
            self._dragging = False
            self._drop_target = -1
        super().mousePressEvent(event)

    def mouseMoveEvent(self, event):
        if (event.buttons() & Qt.LeftButton
                and self._press_row >= 0
                and self._press_pos is not None):

            if (not self._dragging
                    and (event.pos() - self._press_pos).manhattanLength()
                        >= QApplication.startDragDistance()):
                self._dragging = True
                self.viewport().setCursor(Qt.ClosedHandCursor)

            if self._dragging:
                self._drop_target = self.rowAt(event.pos().y())
                self.viewport().update()
                return

        super().mouseMoveEvent(event)

    def mouseReleaseEvent(self, event):
        self.viewport().unsetCursor()

        if (event.button() == Qt.LeftButton
                and self._dragging
                and self._press_row >= 0
                and self._snapshot is not None):

            src = self._press_row
            snap = self._snapshot

            dst = self.rowAt(event.pos().y())
            # Drop below the last row — treat it as targeting the last row
            if dst < 0 and self.rowCount() > 0:
                dst = self.rowCount() - 1

            self._press_row = -1
            self._press_pos = None
            self._snapshot = None
            self._dragging = False
            self._drop_target = -1
            self.viewport().update()

            if dst >= 0 and dst != src:
                self._do_move(src, dst, snap)
                event.accept()
                return

        # Normal click / reset state
        self._press_row = -1
        self._press_pos = None
        self._snapshot = None
        self._dragging = False
        self._drop_target = -1
        self.viewport().update()
        super().mouseReleaseEvent(event)

    # ---------- drawing the indicator line ----------
    def paintEvent(self, event):
        super().paintEvent(event)
        if not self._dragging or self._drop_target < 0:
            return

        y = self.rowViewportPosition(self._drop_target)
        # If dragging down — draw the line below the target row,
        # if dragging up — above it
        if self._drop_target > self._press_row:
            y += self.rowHeight(self._drop_target)

        painter = QPainter(self.viewport())
        painter.setPen(QPen(QColor("#0078ff"), 2, Qt.SolidLine))
        painter.drawLine(0, y, self.viewport().width(), y)

    # ---------- the move itself ----------
    def _do_move(self, src, dst, snapshot):
        # Remove the source row.
        # If dragging down (dst > src), after removal the target position
        # already points to "the place after" the target row, so no
        # additional correction is needed.
        self.removeRow(src)

        # Insert a new row at the target position and restore the content
        self.insertRow(dst)
        for col, (text, widget_state) in enumerate(snapshot):
            # Text cell (Name, IP)
            self.setItem(dst, col, QTableWidgetItem(text))
            # Widget (Protocol, Port)
            widget = self._create_widget_from_state(widget_state)
            if widget is not None:
                self.setCellWidget(dst, col, widget)

        self.selectRow(dst)
        self._renumber_rows()

    # ---------- snapshot / service ----------
    def _read_row(self, row):
        result = []
        for col in range(self.columnCount()):
            item = self.item(row, col)
            text = item.text() if item is not None else ""
            w = self.cellWidget(row, col)
            state = self._read_widget_state(w)
            result.append((text, state))
        return result

    def _read_widget_state(self, widget):
        if widget is None:
            return None
        if isinstance(widget, QComboBox):
            return ("combo", widget.currentText())
        if isinstance(widget, QSpinBox):
            return ("spin", widget.value())
        if isinstance(widget, QLineEdit):
            return ("line", widget.text())
        return None

    def _create_widget_from_state(self, state):
        if state is None:
            return None
        kind, value = state
        if kind == "combo":
            # Already uses the helper - just passes self.protocols
            return _make_protocol_combo(self.protocols, value)
        if kind == "spin":
            sp = QSpinBox()
            sp.setRange(0, 65535)
            sp.setValue(int(value))
            return sp
        if kind == "line":
            le = QLineEdit()
            le.setText(value)
            return le
        return None
    
    def _renumber_rows(self):
        self.setVerticalHeaderLabels(
            [str(i + 1) for i in range(self.rowCount())]
        )


# ------------------ DEVICE DIALOG ------------------

class DeviceDialog(QDialog):
    def __init__(self, racks=None, device=None, parent=None, initial_rack=None, protocols=None):
        super().__init__(parent)
        self.setWindowTitle(QCoreApplication.translate("MainWindow", "Device"))
        self.device = device
        self.racks = racks or []
        # Empty list by default
        self.protocols = list(protocols or [])

        layout = QVBoxLayout(self)
        form = QFormLayout()

        self.rack_install = QComboBox()
        for rack in self.racks:
            self.rack_install.addItem(rack.name)
        if initial_rack is not None:
            idx = self.rack_install.findText(initial_rack.name)
            if idx >= 0:
                self.rack_install.setCurrentIndex(idx)

        self.name = QLineEdit()
        self.position = QSpinBox()
        self.position.setRange(1, RACK_WIDTH_MAX)
        self.size = QSpinBox()
        self.lan_ports = QSpinBox()
        # Maximum number of LAN ports in a device
        self.lan_ports.setRange(0, 48)
        self.san_ports = QSpinBox()
        # Maximum number of SAN ports in a device
        self.san_ports.setRange(0, 48)
        self.comment = QLineEdit()

        form.addRow(QCoreApplication.translate("MainWindow", "Rack") + ":", self.rack_install)
        form.addRow(QCoreApplication.translate("DeviceDialog", "Name") + ":", self.name)
        form.addRow(QCoreApplication.translate("DeviceDialog", "Posizition (U)") + ":", self.position)
        form.addRow(QCoreApplication.translate("MainWindow", "Size (U)") + ":", self.size)
        form.addRow(QCoreApplication.translate("DeviceDialog", "LAN ports") + ":", self.lan_ports)
        form.addRow(QCoreApplication.translate("DeviceDialog", "SAN ports") + ":", self.san_ports)
        form.addRow(QCoreApplication.translate("MainWindow", "Comment") + ":", self.comment)
        layout.addLayout(form)

        layout.addWidget(QLabel(QCoreApplication.translate("DeviceDialog", "Services") + ":"))
        # Create a table with four columns
        self.table = ReorderableTableWidget(0, 4, protocols=self.protocols)
        self.table.setHorizontalHeaderLabels([
            QCoreApplication.translate("DeviceDialog", "Name"),
            QCoreApplication.translate("DeviceDialog", "Protocol"),
            QCoreApplication.translate("DeviceDialog", "IP/DNS name"),
            QCoreApplication.translate("MainWindow", "Port"),
        ])
        # Auto-width by content for all columns
        header = self.table.horizontalHeader()
        header.setSectionResizeMode(0, QHeaderView.ResizeToContents)
        header.setSectionResizeMode(1, QHeaderView.ResizeToContents)
        header.setStretchLastSection(False)
        layout.addWidget(self.table)

        row_btns = QHBoxLayout()
        btn_add = QPushButton(QCoreApplication.translate("DeviceDialog", "Add a row"))
        btn_add.clicked.connect(self._add_empty_row)
        btn_del = QPushButton(QCoreApplication.translate("DeviceDialog", "Delete a row"))
        btn_del.clicked.connect(self._remove_current_row)
        row_btns.addWidget(btn_add)
        row_btns.addWidget(btn_del)
        layout.addLayout(row_btns)

        buttons = QDialogButtonBox(QDialogButtonBox.Ok | QDialogButtonBox.Cancel)
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons)

        if device:
            self.load_data(device)

        # Increase the window width depending on the table width
        self._fit_width_to_table()
        # Connect recalculation to changes
        self.position.valueChanged.connect(self._update_size_limit)
        self.rack_install.currentTextChanged.connect(self._update_size_limit)

        # And call once to apply the rule immediately
        self._update_size_limit()

    # Determine the possible height of a newly added device depending on the rack height itself and the current device position in the rack
    def _update_size_limit(self):
        # Find the selected rack
        rack_name = self.rack_install.currentText()
        rack = next((r for r in self.racks if r.name == rack_name), None)
        max_size = rack.size if rack else RACK_WIDTH_MAX
        # Upper bound of the size = the remainder of the rack from the current position
        remaining = max_size - self.position.value() + 1
        self.size.setRange(1, max(1, remaining))

    def _fit_width_to_table(self):
        # Total width of all columns by their content (works if the header has QHeaderView.ResizeToContents)
        total = self.table.horizontalHeader().length()

        # Vertical header (row numbers), table frame, layout margins
        total += self.table.verticalHeader().width()
        total += self.table.frameWidth() * 2
        total += 40   # a small margin for padding/scrollbar

        # Grow the window, but do not let it "jump" down if the table suddenly becomes narrower. setMinimumWidth does not allow the user to shrink the window below this value, but allows stretching wider.
        if total > self.minimumWidth():
            self.setMinimumWidth(total)

        # Recalculate the layout and fit the window to the new minimum width
        self.adjustSize()

    def _add_empty_row(self):
        # If there are no protocols - warn and do not allow creating a row, otherwise a row with an empty protocol will be created, which cannot be saved
        if not self.protocols:
            QMessageBox.warning(
                self,
                QCoreApplication.translate("DeviceDialog", "No protocols"),
                QCoreApplication.translate(
                    "DeviceDialog",
                    "First, add a protocol "
                    "under Settings → Protocols..."
                ),
            )
            return
        
        row = self.table.rowCount()
        self.table.insertRow(row)
        # Name — empty text
        self.table.setItem(row, 0, QTableWidgetItem(""))

        # Dynamic list of protocols
        combo = _make_protocol_combo(self.protocols)
        combo.setSizeAdjustPolicy(QComboBox.AdjustToContents)
        self.table.setCellWidget(row, 1, combo)
        # IP - empty text
        self.table.setItem(row, 2, QTableWidgetItem(""))
        # Port — spin box from 0 to 65535
        spin = QSpinBox()
        spin.setRange(0, 65535)
        self.table.setCellWidget(row, 3, spin)
        # Increase the window width depending on the table width
        self._fit_width_to_table()

    def _remove_current_row(self):
        row = self.table.currentRow()
        if row >= 0:
            self.table.removeRow(row)

    def load_data(self, s):
        idx = self.rack_install.findText(s.rack_name)
        if idx >= 0:
            self.rack_install.setCurrentIndex(idx)
        self.name.setText(s.name)
        self.position.setValue(s.position)
        self.size.setValue(s.size)
        self.comment.setText(s.comment)
        # Count LAN ports by the length of the list
        self.lan_ports.setValue(len(s.lan_ports))
        # Count SAN ports by the length of the list
        self.san_ports.setValue(len(s.san_ports))

        for name, proto, ip, port in s.interfaces:
            row = self.table.rowCount()
            self.table.insertRow(row)
            # Name
            self.table.setItem(row, 0, QTableWidgetItem(name or ""))
            # If the protocol has already been removed from the settings - _make_protocol_combo will add it to the combobox so that setCurrentText works and data is not lost
            combo = _make_protocol_combo(self.protocols, proto)
            combo.setSizeAdjustPolicy(QComboBox.AdjustToContents)
            self.table.setCellWidget(row, 1, combo)
            # IP
            self.table.setItem(row, 2, QTableWidgetItem(ip))
            # Port
            spin = QSpinBox()
            spin.setRange(0, 65535)
            try:
                spin.setValue(int(port))
            except (TypeError, ValueError):
                spin.setValue(0)
            self.table.setCellWidget(row, 3, spin)
            # Increase the window width depending on the table width
            self._fit_width_to_table()

    def get_data(self):
        s = Device(self.name.text(), self.position.value(), self.size.value())
        s.rack_name = self.rack_install.currentText()
        s.comment = self.comment.text()

        # The user sets the number of ports — generate a list of names "1".."N"
        # The names are kept as strings so that ConnectionDialog, save_xml, load_xml and all other logic work without changes.
        s.lan_ports = [str(i) for i in range(1, self.lan_ports.value() + 1)]
        s.san_ports = [str(i) for i in range(1, self.san_ports.value() + 1)]
        
        for r in range(self.table.rowCount()):
            name_item = self.table.item(r, 0)
            proto_widget = self.table.cellWidget(r, 1)
            ip_item = self.table.item(r, 2)
            port_widget = self.table.cellWidget(r, 3)

            name = name_item.text().strip() if name_item else ""
            # If the protocol is not selected, the row is skipped
            proto = proto_widget.currentText().strip() if proto_widget else ""
            ip = ip_item.text().strip() if ip_item else ""
            port_val = port_widget.value() if isinstance(port_widget, QSpinBox) else 0
            # Empty port = 0 → save as an empty string so the XML does not bloat
            port = str(port_val) if port_val > 0 else ""

            # Save only rows where both IP and protocol are present
            if ip and proto:
                s.interfaces.append((name, proto, ip, port))

        return s



# ------------------- SORTING THE CONNECTIONS TABLE --------------
class _SortableTypeItem(QTableWidgetItem):
    #QTableWidgetItem that compares by Qt.UserRole (numeric key), not by the displayed text. Needed for sorting LAN → SAN
    def __lt__(self, other):
        try:
            return self.data(Qt.UserRole) < other.data(Qt.UserRole)
        except (TypeError, RuntimeError):
            return super().__lt__(other)


        
# ------------------ CONNECTION DIALOG ------------------

class ConnectionDialog(QDialog):
    def __init__(self, devices, connections=None, parent=None):
        super().__init__(parent)
        self.setWindowTitle(QCoreApplication.translate("ConnectionDialog", "Connections"))
        # Minimum window width 700 pixels
        self.setMinimumWidth(700)
        self.devices = devices
        self.connections = connections or []

        layout = QVBoxLayout(self)

        self.conn_type = QComboBox()
        self.conn_type.addItems(["LAN", "SAN"])

        self.s1 = QComboBox()
        self.s2 = QComboBox()
        self.port1 = QComboBox()
        self.port2 = QComboBox()

        # Stretch the comboboxes so long names and "1 → dev-name" are not clipped and do not force a tiny window width
        for w in (self.conn_type, self.s1, self.s2, self.port1, self.port2):
            w.setMinimumWidth(250)

        # Grid: column 0 — labels, column 1 — devices, column 2 — ports
        grid = QGridLayout()
        grid.addWidget( QLabel(QCoreApplication.translate("ConnectionDialog", "Type") + ":"), 0, 0)
        # spans columns 1–2
        grid.addWidget(self.conn_type, 0, 1, 1, 2)
        # Row 1: Device 1 + Port 1
        grid.addWidget(QLabel(QCoreApplication.translate("MainWindow", "Device") + " 1:"), 1, 0)
        grid.addWidget(self.s1, 1, 1)
        grid.addWidget(QLabel(QCoreApplication.translate("MainWindow", "Port") + ":"), 1, 2)
        grid.addWidget(self.port1, 1, 3)
        # Row 2: Device 2 + Port 2
        grid.addWidget(QLabel(QCoreApplication.translate("MainWindow", "Device") + " 2:"), 2, 0)
        grid.addWidget(self.s2, 2, 1)
        grid.addWidget(QLabel(QCoreApplication.translate("MainWindow", "Port") + ":"), 2, 2)
        grid.addWidget(self.port2, 2, 3)

        # So that the device and port columns stretch evenly
        grid.setColumnStretch(1, 1)
        grid.setColumnStretch(3, 1)

        layout.addLayout(grid)

        # Table of existing connections
        layout.addWidget(QLabel(QCoreApplication.translate("ConnectionDialog", "Existing connections") + ":"))
        self.conn_table = QTableWidget(0, 5)
        self.conn_table.setHorizontalHeaderLabels([
            QCoreApplication.translate("ConnectionDialog", "Type"),
            QCoreApplication.translate("ConnectionDialog", "From"),
            QCoreApplication.translate("MainWindow", "Port") + " 1",
            QCoreApplication.translate("ConnectionDialog", "To"),
            QCoreApplication.translate("MainWindow", "Port") + " 2"
        ])
        self.conn_table.horizontalHeader().setStretchLastSection(True)
        # Read-only — a reference table
        self.conn_table.setEditTriggers(QAbstractItemView.NoEditTriggers)
        self.conn_table.setSelectionBehavior(QAbstractItemView.SelectRows)
        self.conn_table.setSelectionMode(QAbstractItemView.SingleSelection)
        self.conn_table.setAlternatingRowColors(True)
        # Enable sorting by clicking the header
        self.conn_table.setSortingEnabled(True)
        # Sort by the "Type" column (0). Order - by the UserRole value
        self.conn_table.sortByColumn(0, Qt.AscendingOrder)
        layout.addWidget(self.conn_table)
        self._fill_connections_table()

        buttons = QDialogButtonBox(QDialogButtonBox.Ok | QDialogButtonBox.Cancel)
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons)

        # Refresh port lists when the connection type or device changes
        self.conn_type.currentTextChanged.connect(self._refresh_all_ports)
        self.s1.currentTextChanged.connect(self._refresh_port1)
        self.s2.currentTextChanged.connect(self._refresh_port2)

        # Initial filling of device and port lists
        self._refresh_devices_lists()
        self._refresh_all_ports()

    # Helper methods
    # Fill the table of existing connections
    def _fill_connections_table(self):
        # Fill with sorting disabled - otherwise Qt will re-sort rows right during insertRow/setItem and data will fall apart
        self.conn_table.setSortingEnabled(False)
        try:
            self.conn_table.setRowCount(0)
            for c in self.connections:
                row = self.conn_table.rowCount()
                self.conn_table.insertRow(row)

                type_item = _SortableTypeItem(c.conn_type)
                type_item.setData(Qt.UserRole, 0 if c.conn_type == "LAN" else 1)
                self.conn_table.setItem(row, 0, type_item)
                self.conn_table.setItem(row, 1, QTableWidgetItem(c.s1.name))
                self.conn_table.setItem(row, 2, QTableWidgetItem(c.port1))
                self.conn_table.setItem(row, 3, QTableWidgetItem(c.s2.name))
                self.conn_table.setItem(row, 4, QTableWidgetItem(c.port2))
        finally:
            self.conn_table.setSortingEnabled(True)
            self.conn_table.sortByColumn(0, Qt.AscendingOrder)

    def _find_device(self, name):
        return next((s for s in self.devices if s.name == name), None)

    def _refresh_devices_lists(self):
        # Fills s1/s2 only with devices that have ports of the selected type (LAN or SAN). Preserves the current selection if it remains valid.
        conn_type = self.conn_type.currentText()

        # Save the current selection
        cur1 = self.s1.currentText()
        cur2 = self.s2.currentText()

        def has_ports(device):
            # A device is considered suitable if it has at least one port of the required type
            if conn_type == "SAN":
                return bool(device.san_ports)
            return bool(device.lan_ports)

        # Filter and sort (case-insensitive)
        eligible = [s for s in self.devices if has_ports(s)]
        eligible.sort(key=lambda s: s.name.casefold())

        # Block signals so clear/addItem do not trigger _refresh_port* and do not lose the selection during filling
        self.s1.blockSignals(True)
        self.s2.blockSignals(True)
        try:
            self.s1.clear()
            self.s2.clear()
            for s in eligible:
                self.s1.addItem(s.name)
                self.s2.addItem(s.name)

            # Try to restore the previous selection
            if cur1:
                idx1 = self.s1.findText(cur1)
                if idx1 >= 0:
                    self.s1.setCurrentIndex(idx1)
            if cur2:
                idx2 = self.s2.findText(cur2)
                if idx2 >= 0:
                    self.s2.setCurrentIndex(idx2)
        finally:
            self.s1.blockSignals(False)
            self.s2.blockSignals(False)

    def _ports_for(self, device):
        # Returns the list of ports of the selected device depending on the connection type
        if not device:
            return []
        if self.conn_type.currentText() == "SAN":
            return list(device.san_ports)
        return list(device.lan_ports)

    # Find the device on the other end by existing connections
    def _peer_for_port(self, device, port, conn_type):
        # Returns the second device if this port is already used in a connection of the specified type. Otherwise None.
        for c in self.connections:
            if c.conn_type != conn_type:
                continue
            if c.s1 is device and c.port1 == port:
                return c.s2
            if c.s2 is device and c.port2 == port:
                return c.s1
        return None
    
    def _update_port_combo(self, combo, device):
        # Refills the dropdown list of ports for the specified device
        conn_type = self.conn_type.currentText()
        combo.blockSignals(True)
        try:
            combo.clear()

            if device:
                for port in self._ports_for(device):
                    peer = self._peer_for_port(device, port, conn_type)
                    if peer is not None:
                        display = f"{port} → {peer.name}"
                    else:
                        display = port
                    # First argument — what the user sees, second — what currentData() will return (the bare port number)
                    combo.addItem(display, port)

            # If there is at least one port — select the first one; otherwise (no ports) — nothing remains, the combobox is empty
            if combo.count() > 0:
                combo.setCurrentIndex(0)
        finally:
            combo.blockSignals(False)

    def _refresh_all_ports(self):
        self._refresh_devices_lists()
        self._refresh_port1()
        self._refresh_port2()

    def _refresh_port1(self):
        dev = self._find_device(self.s1.currentText())
        self._update_port_combo(self.port1, dev)

    def _refresh_port2(self):
        dev = self._find_device(self.s2.currentText())
        self._update_port_combo(self.port2, dev)

    # Get the result
    def get_data(self, devices):
        name1 = self.s1.currentText()
        name2 = self.s2.currentText()
        if not name1 or not name2 or name1 == name2:
            return None
        dev1 = next((s for s in devices if s.name == name1), None)
        dev2 = next((s for s in devices if s.name == name2), None)
        if not dev1 or not dev2:
            return None

        # Take userData, not the displayed text
        port1 = (self.port1.currentData() or "").strip()
        port2 = (self.port2.currentData() or "").strip()

        conn_type = self.conn_type.currentText()

        # Do not allow taking already used ports
        #if port1 and self._peer_for_port(dev1, port1, conn_type) is not None:
        #    return None
        #if port2 and self._peer_for_port(dev2, port2, conn_type) is not None:
        #    return None
    
        return Connection(
            dev1, dev2,
            conn_type=conn_type,
            port1=port1,
            port2=port2,
        )


# ------------------ PROTOCOL DIALOG ------------------

class ProtocolDialog(QDialog):
    def __init__(self, protocol_apps=None, default_ports=None, parent=None):
        super().__init__(parent)
        self.setWindowTitle(QCoreApplication.translate("ProtocolDialog", "Protocols"))
        self.setMinimumWidth(700)

        layout = QVBoxLayout(self)

        # Table Protocol / Application path / Default port
        self.table = QTableWidget(0, 3)
        self.table.setHorizontalHeaderLabels([
            QCoreApplication.translate("ProtocolDialog", "Protocol"),
            QCoreApplication.translate("ProtocolDialog", "Path to the application"),
            QCoreApplication.translate("ProtocolDialog",  "Default port")
        ])
        header = self.table.horizontalHeader()
        header.setSectionResizeMode(0, QHeaderView.ResizeToContents)
        header.setSectionResizeMode(1, QHeaderView.Stretch)
        header.setSectionResizeMode(2, QHeaderView.ResizeToContents)
        header.setStretchLastSection(False)
        self.table.setSelectionBehavior(QAbstractItemView.SelectRows)
        self.table.setSelectionMode(QAbstractItemView.SingleSelection)
        layout.addWidget(self.table)

        # Fill the table with values from the passed dictionary
        apps = protocol_apps or {}
        ports = default_ports or {}
        for proto, path in apps.items():
            row = self.table.rowCount()
            self.table.insertRow(row)
            self.table.setItem(row, 0, QTableWidgetItem(proto))
            self.table.setItem(row, 1, QTableWidgetItem(path or ""))

            port_val = ports.get(proto, "")
            self.table.setItem(
                row, 2,
                QTableWidgetItem(str(port_val) if port_val not in ("", None) else "")
            )

        # Row management buttons
        row_btns = QHBoxLayout()
        btn_add = QPushButton(QCoreApplication.translate("ProtocolDialog", "Add a row"))
        btn_add.clicked.connect(self._add_empty_row)
        btn_del = QPushButton(QCoreApplication.translate("ProtocolDialog", "Delete a row"))
        btn_del.clicked.connect(self._remove_current_row)
        row_btns.addWidget(btn_add)
        row_btns.addWidget(btn_del)
        layout.addLayout(row_btns)

        # OK / Cancel buttons
        buttons = QDialogButtonBox(QDialogButtonBox.Ok | QDialogButtonBox.Cancel)
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons)

    def _add_empty_row(self):
        row = self.table.rowCount()
        self.table.insertRow(row)
        self.table.setItem(row, 0, QTableWidgetItem(""))
        self.table.setItem(row, 1, QTableWidgetItem(""))
        self.table.setItem(row, 2, QTableWidgetItem(""))
        # Set the focus to the new row immediately so it is convenient to edit
        self.table.setCurrentCell(row, 0)

    def _remove_current_row(self):
        row = self.table.currentRow()
        if row >= 0:
            self.table.removeRow(row)

    def get_data(self):
        # Return a pair (apps, ports)
        apps = {}
        ports = {}

        for r in range(self.table.rowCount()):
            proto_item = self.table.item(r, 0)
            path_item = self.table.item(r, 1)
            port_item = self.table.item(r, 2)

            proto = proto_item.text().strip() if proto_item else ""
            path = path_item.text().strip() if path_item else ""
            port_str = port_item.text().strip() if port_item else ""

            if not proto:
                continue
            apps[proto] = path

            try:
                val = int(port_str)
                if 0 < val < 65536:
                    ports[proto] = val
            except (TypeError, ValueError):
                pass
        return apps, ports

# ------------------ DEVICE PROPERTIES ------------------

class DeviceItem(QGraphicsRectItem):
    def __init__(self, device, rack_x, rack_bottom, app):
        width = RACK_WIDTH
        height = device.size * UNIT_PX
        super().__init__(0, 0, width, height)
        # Define the device layer so that devices are above the rack layer (racks Z=0, devices Z=5, connections Z=10, yellow dots Z=20, selected device Z=50, selection rectangle Z=90)
        self.setZValue(5)

        self.device = device
        self.rack_x = rack_x
        self.rack_bottom = rack_bottom
        self.app = app

        # To draw black borders
        self.setPen(QPen(Qt.black))
        self.setFlags(
            QGraphicsItem.ItemIsMovable
            | QGraphicsItem.ItemSendsGeometryChanges
              # The object is selectable, i.e. when clicked, its border becomes dashed
            | QGraphicsItem.ItemIsSelectable
        )

        # Enable receiving mouse hover events (otherwise hoverEnterEvent will not be called)
        self.setAcceptHoverEvents(True)

        self.text = QGraphicsTextItem(device.name, self)
        # Position of the device name text (how far right, how far down)
        self.text.setPos(1, -5)

        self._last_valid_pos = QPointF(0, 0)
        # List of link highlight frames (LAN-blue, SAN-purple)
        self._highlights = []

    # Redraw the border of the selected device; called automatically when the device is selected, no explicit paint call is needed
    def paint(self, painter, option, widget=None):
        # Copy option and remove State_Selected so Qt does not draw the default dashed border
        opt = QStyleOptionGraphicsItem(option)
        opt.state &= ~QStyle.State_Selected

        r = self.rect()

        # Group interfaces by IP and by ports within an IP
        ip_groups = {}      # ip -> [port_int, ...]
        ip_order = []       # order of appearance of IPs
        for name, proto, ip, port in self.device.interfaces:
            ip = (ip or "").strip()
            if not ip:
                continue
            real_port = _resolve_port(proto, port, self.app.default_ports)
            if real_port is None:
                continue
            if ip not in ip_groups:
                ip_groups[ip] = []
                ip_order.append(ip)
            if real_port not in ip_groups[ip]:
                ip_groups[ip].append(real_port)

        if not ip_order:
            # No IP — the device is entirely gray
            painter.setPen(self.pen())
            painter.setBrush(QBrush(QColor("#c8c8c8")))
            painter.drawRect(r)
        else:
            # Divide the width into N equal strips — one per unique IP
            n_ips = len(ip_order)
            ip_w = r.width() / n_ips

            painter.setPen(Qt.NoPen)
            for i, ip in enumerate(ip_order):
                ports = ip_groups[ip]
                n_ports = len(ports)
                x = r.x() + i * ip_w

                if n_ports == 1:
                    # One port - color the whole vertical strip by its status
                    status = self.device.ip_port_status.get((ip, ports[0]))
                    if status is True:
                        # Pale green
                        #color = QColor("#82dc82")
                        # Even paler green
                        color = QColor("#95e195")
                    elif status is False:
                        # Muted red
                        #color = QColor("#e36363")
                        # Even more muted red
                        color = QColor("#ea8c8c")
                    else:
                        # Gray
                        color = QColor("#c8c8c8")
                    painter.setBrush(QBrush(color))
                    painter.drawRect(QRectF(x, r.y(), ip_w, r.height()))
                else:
                    # Multiple ports - horizontal sub-strips
                    port_h = r.height() / n_ports
                    for j, port in enumerate(ports):
                        status = self.device.ip_port_status.get((ip, port))
                        if status is True:
                            color = QColor("#95e195")
                        elif status is False:
                            color = QColor("#ea8c8c")
                        else:
                            color = QColor("#c8c8c8")
                        painter.setBrush(QBrush(color))
                        painter.drawRect(QRectF(x, r.y() + j * port_h, ip_w, port_h))

            # Outer border
            painter.setPen(self.pen())
            painter.setBrush(Qt.NoBrush)
            painter.drawRect(r)

        # Selection border — as before
        if option.state & QStyle.State_Selected:
            painter.setPen(QPen(QColor("#ffffff"), 2, Qt.DashLine))
            painter.setBrush(Qt.NoBrush)
            painter.drawRect(r)

    # --- "unit <-> pixels" conversion ---
    def _top_y_for_position(self, position):
        # Scene Y coordinate of the top of the device for the given position (U, 1-based from the bottom)
        return self.rack_bottom - (position + self.device.size - 1) * UNIT_PX

    def _position_for_top_y(self, y):
        # Position (U) from the top coordinate
        return int(round((self.rack_bottom - y) / UNIT_PX)) - self.device.size + 1

    def itemChange(self, change, value):
        # Determine if the device is selected
        if change == QGraphicsItem.ItemSelectedHasChanged:
            # Then move it to the topmost layer; if deselected, back to the general device layer (racks Z=0, devices Z=5, connections Z=10, yellow dots Z=20, selected device Z=50, selection rectangle Z=90)
            self.setZValue(50 if value else 5)
            self.update()
            return value
    
        if change == QGraphicsItem.ItemPositionChange:
            # Determine the target rack by the X coordinate of the center
            center_x = value.x() + self.rect().width() / 2
            target_rack, target_x = self.app.nearest_rack_for_x(center_x)
            if target_rack is None:
                return self._last_valid_pos

            # X — snap to the left edge of the found rack
            x = target_x

            # Y — snap to the unit grid (+2 compensates for the text offset)
            y = round(value.y() / UNIT_PX) * UNIT_PX + 2

            # Vertical limit within the bounds of the TARGET rack
            rack_size = target_rack.size
            max_pos = max(1, rack_size - self.device.size + 1)
            pos = int(round((self.rack_bottom - y) / UNIT_PX)) - self.device.size + 1
            pos = max(1, min(pos, max_pos))
            y = self._top_y_for_position(pos)

            new_pos = QPointF(x, y)

            if self._overlaps_other(new_pos, target_rack):
                return self._last_valid_pos
            return new_pos

        if change == QGraphicsItem.ItemPositionHasChanged:
            self._last_valid_pos = self.pos()

            # Determine which rack the item is currently attached to
            center_x = self.x() + self.rect().width() / 2
            target_rack, target_x = self.app.nearest_rack_for_x(center_x)

            if target_rack is not None:
                # Update the X cache — otherwise the next ItemPositionChange
                # will snap the item to the old rack
                self.rack_x = target_x

                # Immediately move the device in the model so visual and data do not diverge for even a single frame
                if self.device.rack_name != target_rack.name:
                    self.app.reassign_device_to_rack(self.device, target_rack)

                # Recalculate the U position taking into account the target rack size
                rack_size = target_rack.size
                new_position = self._position_for_top_y(self.y())
                max_pos = rack_size - self.device.size + 1
                new_position = max(1, min(new_position, max_pos))
                self.device.position = new_position

            self.app.update_connections()
            self._sync_all_highlights()

        return super().itemChange(change, value)

    def _overlaps_other(self, new_pos, target_rack):
        scene = self.scene()
        if scene is None:
            return False

        my_top = new_pos.y()
        my_bottom = my_top + self.rect().height()

        for item in scene.items():
            if item is self:
                continue
            if not isinstance(item, DeviceItem):
                continue
            # Compare only with devices of the target rack
            if item.device.rack_name != target_rack.name:
                continue

            other_top = item.y()
            other_bottom = other_top + item.rect().height()
            if my_top < other_bottom and my_bottom > other_top:
                return True
        return False

    def hoverEnterEvent(self, event):
        # Show the comment on mouse hover
        super().hoverEnterEvent(event)
        comment = (self.device.comment or "").strip()
        if comment:
            self.app.show_device_tooltip(comment, event.screenPos())
        event.accept()

    def hoverLeaveEvent(self, event):
        super().hoverLeaveEvent(event)
        # The mouse left the device - hide the tooltip. If it should stay for 10 seconds, comment out this line
        self.app.hide_device_tooltip()
        event.accept()

    # Device context menu
    def contextMenuEvent(self, event):
        menu = QMenu()

        if self.device.interfaces:
            for name, proto, ip, port in self.device.interfaces:
                # Build the label "protocol → ip" or "name → ip"
                label = f"{proto} → {ip}"
                if name:
                    label = f"{name} → {ip}"
                act = menu.addAction(label)
                # Pass the port as the third argument to launch
                act.triggered.connect(lambda _, p=proto, i=ip, pt=port: self.launch(p, i, pt))
            menu.addSeparator()

        act_edit = menu.addAction(QCoreApplication.translate("DeviceItem", "Edit device..."))
        act_edit.triggered.connect(lambda: self.app.edit_device(self.device))

        act_del = menu.addAction(QCoreApplication.translate("DeviceItem", "Delete device..."))
        act_del.triggered.connect(lambda: self.app.delete_device(self.device))

        menu.exec_(event.screenPos())

    def launch(self, proto, ip, port=""):
        app_path = self.app.protocol_apps.get(proto)
        if not app_path:
            QMessageBox.warning(None,
                                QCoreApplication.translate("MainWindow", "Error"),
                                QCoreApplication.translate("DeviceItem", "Application path not specified for protocol {0}").format(proto),
            )
            return
        port = (port or "").strip()
        try:
            if proto == "SSH":
                # PuTTY: a non-standard port is set with the -P key (uppercase)
                cmd = [app_path, "-ssh", ip]
                if port:
                    cmd += ["-P", port]
                subprocess.Popen(cmd)
            elif proto == "RDP":
                # mstsc: the port is written directly into the address — /v:host:port
                if port:
                    subprocess.Popen([app_path, f"/v:{ip}:{port}"])
                else:
                    subprocess.Popen([app_path, f"/v:{ip}"])

            elif proto == "HTTP":
                # Chrome: port in the URL
                url = f"http://{ip}:{port}" if port else f"http://{ip}"
                subprocess.Popen([app_path, url])

            elif proto == "HTTPS":
                url = f"https://{ip}:{port}" if port else f"https://{ip}"
                subprocess.Popen([app_path, url])

            else:
                # Other protocols: bare IP without port
                _run_elevated(app_path)

        except Exception as e:
            QMessageBox.critical(None, QCoreApplication.translate("MainWindow", "Error"), str(e))

    def set_ip_port_status(self, ip, port, ok):
        # Store the status of the (ip, port) pair and redraw the strips
        ip = (ip or "").strip()
        if not ip or port is None:
            return
        self.device.ip_port_status[(ip, int(port))] = bool(ok)
        self.update()

    # The following are functions for drawing highlight frames of connected devices
    def add_highlight(self, color):
        # Add a highlight frame around the device. Identical colors are not duplicated
        scene = self.scene()
        if scene is None:
            return

        # Do not duplicate a frame of the same color
        for existing in self._highlights:
            try:
                if existing.pen().color() == color:
                    return
            except RuntimeError:
                pass

        # Outward offset — so that LAN and SAN frames do not overlap
        offset = 3 + 3 * len(self._highlights)
        r = self.rect().adjusted(-offset, -offset, offset, offset)

        rect_item = QGraphicsRectItem(r)
        # Draw a rectangle 2 pixels thick and dashed
        rect_item.setPen(QPen(color, 2, Qt.DashLine))
        rect_item.setBrush(QBrush(Qt.NoBrush))
        rect_item.setZValue(90)                              # above everything except the window (the highest level: racks Z=0, devices Z=5, connections Z=10, yellow dots Z=20, selected device Z=50, selection rectangle Z=90)
        rect_item.setAcceptedMouseButtons(Qt.NoButton)       # does not intercept clicks
        rect_item.setFlag(QGraphicsItem.ItemIsSelectable, False)

        scene.addItem(rect_item)
        self._sync_highlight_pos(rect_item)
        self._highlights.append(rect_item)

    def clear_highlights(self):
        # Remove all highlight frames from the scene
        try:
            scene = self.scene()
        except RuntimeError:
            # The device object itself has already been deleted — do nothing
            self._highlights.clear()
            return

        for item in self._highlights:
            try:
                if scene is not None:
                    scene.removeItem(item)
            except RuntimeError:
                # The Qt object has already been deleted (e.g., was scene.clear())
                pass
        self._highlights.clear()

    def _sync_highlight_pos(self, item):
        # Snap the frame to the current device rectangle in scene coordinates
        r = self.rect()
        top_left = self.mapToScene(r.topLeft())
        item.setRect(QRectF(top_left, r.size()))

    def _sync_all_highlights(self):
        for item in self._highlights:
            try:
                self._sync_highlight_pos(item)
            except RuntimeError:
                pass


# ---------------------- TELNET --------------------------------------
class TelnetWorker(QThread):
    # Signal per endpoint: (ip, port, ok)
    result = pyqtSignal(str, int, bool)

    def __init__(self, endpoints, timeout_sec):
        super().__init__()
        # endpoints — list of tuples (ip, port_int)
        self.endpoints = list(endpoints)
        self.timeout_sec = timeout_sec
        self._stopped = False

    def run(self):
        for ip, port in self.endpoints:
            if self._stopped:
                break
            if not ip or not port:
                continue
            ok = self._check_one(ip, port)
            if self._stopped:
                break
            self.result.emit(ip, port, ok)

    def _check_one(self, ip, port):
        # Open a TCP connection with a timeout — exactly what telnet host port does.
        # True — the port is listening, False — the connection was not established.
        try:
            sock = socket.create_connection((ip, port),
                                            timeout=self.timeout_sec)
            sock.close()
            return True
        except Exception:
            return False

    def stop(self):
        self._stopped = True


# ------------------ CONNECTION ANIMATION ------------------

class AnimatedConnection:
    def __init__(self, scene, item1, item2, conn_type):
        self.scene = scene
        self.item1 = item1
        self.item2 = item2
        self.conn_type = conn_type
        self.progress = 0
        self.dots = []
        self.line = None

    # ---------- helpers ----------
    def _rack_top(self, item):
        # Scene-Y of the top edge of the rack in which the given device is located. If for some reason the rack could not be found — return the bottom
        # edge of the rack (then we will simply go above the device level)
        try:
            rack = item.app._rack_of(item.device)
            if rack is not None:
                return item.rack_bottom - rack.size * UNIT_PX
        except Exception:
            pass
        return item.rack_bottom

    def _build_path(self):
        # Build an orthogonal route from the edge of the first device to the edge of the second.
        #   LAN — bypass on the left side of the racks (use the left sides of the devices).
        #   SAN — bypass on the right side of the racks (use the right sides of the devices).
        rect1 = self.item1.sceneBoundingRect()
        rect2 = self.item2.sceneBoundingRect()

        rack1_x = self.item1.rack_x
        rack2_x = self.item2.rack_x

        is_san = (self.conn_type == "SAN")

        if is_san:
            # SAN — the right side of each device and bypass on the right of the rack
            p1_side = QPointF(rect1.right(), rect1.center().y())
            p2_side = QPointF(rect2.right(), rect2.center().y())
            go_1 = rack1_x + RACK_WIDTH + 15
            go_2 = rack2_x + RACK_WIDTH + 15
        else:
            # LAN — the left side of each device and bypass on the left of the rack
            p1_side = QPointF(rect1.left(), rect1.center().y())
            p2_side = QPointF(rect2.left(), rect2.center().y())
            go_1 = rack1_x - 15
            go_2 = rack2_x - 15

        if rack1_x == rack2_x:
            # Same rack: a U-shaped bypass on the chosen side
            return [
                p1_side,
                QPointF(go_1, p1_side.y()),
                QPointF(go_1, p2_side.y()),
                p2_side,
            ]

        # Different racks: go out to the side, rise above both racks, go horizontally to the second rack, go down to the level of device 2
        top_y = min(self._rack_top(self.item1),
                    self._rack_top(self.item2)) - 25

        # LAN lines are drawn 5 px higher than SAN lines
        if self.conn_type == "LAN":
            top_y -= 15

        return [
            p1_side,
            QPointF(go_1, p1_side.y()),
            QPointF(go_1, top_y),
            QPointF(go_2, top_y),
            QPointF(go_2, p2_side.y()),
            p2_side,
        ]

    def _point_on_path(self, path, distance, total_length):
        # Return the point on the polyline at the given distance from the start; distance automatically "wraps" by length
        if total_length <= 0 or len(path) < 2:
            return path[0]

        d = distance % total_length
        accum = 0.0
        for i in range(len(path) - 1):
            seg_len = math.hypot(path[i + 1].x() - path[i].x(),
                                 path[i + 1].y() - path[i].y())
            if seg_len < 1e-6:
                continue
            if accum + seg_len >= d:
                t = (d - accum) / seg_len
                x = path[i].x() + (path[i + 1].x() - path[i].x()) * t
                y = path[i].y() + (path[i + 1].y() - path[i].y()) * t
                return QPointF(x, y)
            accum += seg_len
        return path[-1]

    # ---------- redraw ----------
    def update(self):
        path = self._build_path()

        # Remove the old line
        if self.line:
            self.scene.removeItem(self.line)

        if self.conn_type == "LAN":
            pen = QPen(QColor("#0078ff"), 2, Qt.SolidLine)
        else:
            pen = QPen(QColor("#c800c8"), 2, Qt.SolidLine)

        # Draw the orthogonal route as a single QPainterPath
        qpath = QPainterPath(path[0])
        for pt in path[1:]:
            qpath.lineTo(pt)

        self.line = self.scene.addPath(qpath, pen, QBrush(Qt.NoBrush))
        # Connection layer (racks Z=0, devices Z=5, connections Z=10, yellow dots Z=20, selected device Z=50, selection rectangle Z=90)
        self.line.setZValue(10)

        # Clear old dots
        for d in self.dots:
            self.scene.removeItem(d)
        self.dots.clear()

        # Compute the total length of the polyline
        total_length = 0.0
        for i in range(len(path) - 1):
            total_length += math.hypot(path[i + 1].x() - path[i].x(),
                                       path[i + 1].y() - path[i].y())

        if total_length < 1:
            return

        # Step and number of dots
        dot_count = max(2, int(total_length / 80))
        # Dot speed
        speed_px = 6
        dot_gap = total_length / dot_count

        for i in range(dot_count):
            dist = (self.progress * speed_px + i * dot_gap) % total_length
            pt = self._point_on_path(path, dist, total_length)
            dot = self.scene.addEllipse(pt.x() - 2, pt.y() - 2, 4, 4,
                                        QPen(Qt.NoPen), QBrush(Qt.yellow))
            # Layer for dots so they are always above lines (racks Z=0, devices Z=5, connections Z=10, yellow dots Z=20, selected device Z=50, selection rectangle Z=90)
            dot.setZValue(20)
            self.dots.append(dot)

        self.progress += 1

    def clear(self):
        if self.line:
            self.scene.removeItem(self.line)
            self.line = None
        for d in self.dots:
            self.scene.removeItem(d)
        self.dots.clear()


# ------------------ IMAGE SCALING ------------------

class GraphicsView(QGraphicsView):
    def wheelEvent(self, e):
        # On zoom in the step is 1.2, on zoom out the step is 0.8
        factor = 1.2 if e.angleDelta().y() > 0 else 0.8
        self.scale(factor, factor)


# ------------------ MAIN WINDOW ------------------

class MainWindow(QMainWindow):
    def __init__(self):
        super().__init__()
        self.setWindowTitle("EasyRackView")
        self.setWindowIcon(QIcon(resource_path("image.ico")))
        self._translator = None
        self._current_lang = "en"
        # Initial window size
        self.setGeometry(100, 100, 1200, 700)

        self.racks = []
        self.connections = []
        self.device_items = {}       # id(device) -> DeviceItem
        self.animated_connections = []

        # Initially there are no protocols - they will appear only from XML or when added manually via Settings → Protocols
        self.protocol_apps = {}
        # Default ports for protocols — edited in Settings → Protocols
        self.default_ports = {}
        # Default timeout value, sec
        self.telnet_timeout = 10

        self.scene = QGraphicsScene()

        self.view = GraphicsView(self.scene)
        self.view.setRenderHint(QPainter.Antialiasing)
        self.setCentralWidget(self.view)

        # Animation timer
        self.anim_timer = QTimer()
        self.anim_timer.timeout.connect(self.animate)
        self.anim_timer.start(100)

        # The only active telnet worker (or None if nothing is being monitored right now)
        self.telnet_worker = None
        # Flag that monitoring is currently active (whether to start the next cycle after the current one finishes)
        self._monitor_running = False
        # Restored monitoring state from XML (None — not set, True/False — from config)
        self._restore_monitor_running = None

        # Map ip -> {"devices": [Device, ...], "ports": set(int)}
        self._ip_data = {}
        # IP statistics (total — how many IPs, ok — how many are active)
        self._ip_stats = {"total": 0, "ok": 0}
        # Status of each port: (ip, port_int) -> True/False/None
        self._port_state = {}
        # Derived IP status: ip -> True/False/None
        self._ip_state = {}
        
        # Popup tooltip with the device comment
        self._tooltip_popup = None

        # Used for drawing highlight frames of connected devices
        self.scene.selectionChanged.connect(self.on_selection_changed)

        self.create_menu()
        self.create_statusbar()
        # Auto-load the easyackview.xml configuration on startup
        self.auto_load_config()

    # ------------------ MAIN MENU ------------------
    def create_menu(self):
        m = self.menuBar()

        file_menu = m.addMenu(QCoreApplication.translate("MainWindow", "File"))
        file_menu.addAction(QCoreApplication.translate("MainWindow", "Save XML") + "...", self.save_xml)
        file_menu.addAction(QCoreApplication.translate("MainWindow", "Open XML") + "...", lambda: self.load_xml())
        file_menu.addAction(QCoreApplication.translate("MainWindow", "Quit"), self.close)

        data = m.addMenu(QCoreApplication.translate("MainWindow", "Devices"))
        data.addAction(QCoreApplication.translate("MainWindow", "Add rack") + "...", self.add_rack)
        data.addAction(QCoreApplication.translate("MainWindow", "Add device") + "...", self.add_device)
        data.addAction(QCoreApplication.translate("MainWindow", "Connect devices") + "...", self.add_connection)

        monitor = m.addMenu(QCoreApplication.translate("MainWindow", "Monitoring"))
        monitor.addAction(QCoreApplication.translate("MainWindow", "Start"), self.start_monitor)
        monitor.addAction(QCoreApplication.translate("MainWindow", "Stop"), self.stop_monitor)

        settings = m.addMenu(QCoreApplication.translate("MainWindow", "Settings"))
        settings.addAction(QCoreApplication.translate("MainWindow", "Protocols") + "...", self.edit_protocols)
        settings.addAction(QCoreApplication.translate("MainWindow", "Telnet timeout") + "...", self.set_telnet_timeout)
        settings.addAction(QCoreApplication.translate("MainWindow", "Languange") + "...", self.choose_language)
        settings.addAction(QCoreApplication.translate("MainWindow", "About"), self.about)

    # ------------------ CREATING THE STATUSBAR ------------------
    def create_statusbar(self):
        sb = self.statusBar()

        # Permanent hint text on the left
        self.status_label = QLabel(QCoreApplication.translate("MainWindow", "Working"))
        sb.addWidget(self.status_label)

        # Permanent widgets on the right
        self.racks_label = QLabel(QCoreApplication.translate("MainWindow", "Racks") + ": 0")
        self.devices_label = QLabel(QCoreApplication.translate("MainWindow", "Devices") + ": 0")
        self.monitor_label = QLabel(QCoreApplication.translate("MainWindow", "Monitoring") + ": " + QCoreApplication.translate("MainWindow", "off"))

        sb.addPermanentWidget(self.racks_label)
        sb.addPermanentWidget(self.devices_label)
        sb.addPermanentWidget(self.monitor_label)

    # ------------------ UPDATING THE STATUSBAR ------------------
    def update_statusbar(self):
        total_devices = sum(len(r.devices) for r in self.racks)
        self.racks_label.setText(QCoreApplication.translate("MainWindow", "Racks") + ": " + str(len(self.racks)))
        self.devices_label.setText(QCoreApplication.translate("MainWindow", "Devices") + ": " + str(total_devices))

    # ------------------ WORKING WITH TOOLTIPS FROM COMMENTS --------------------
    def show_device_tooltip(self, text, screen_pos):
        # Show a tooltip with the text near the cursor and keep it for 10 seconds. Remove the previous one if it is still visible
        self.hide_device_tooltip()

        lbl = QLabel(text)
        # ToolTip + FramelessWindowHint → a frameless window on top of all windows that does not take focus
        lbl.setWindowFlags(Qt.ToolTip | Qt.FramelessWindowHint)
        lbl.setAttribute(Qt.WA_ShowWithoutActivating, True)
        lbl.setStyleSheet(
            "QLabel {"
            "  background-color: #FFFFE0;"   # light yellow background, like native tooltips
            "  color: #000000;"
            "  border: 1px solid #808080;"
            "  padding: 4px 8px;"
            "}"
        )
        lbl.setWordWrap(True)
        lbl.setMaximumWidth(400)

        # Offset from the cursor so the tooltip does not cover the device itself
        lbl.move(screen_pos + QPoint(15, 15))
        lbl.show()

        self._tooltip_popup = lbl

    def hide_device_tooltip(self):
        # Hide the tooltip if necessary
        if self._tooltip_popup is not None:
            self._tooltip_popup.close()
            self._tooltip_popup.deleteLater()
            self._tooltip_popup = None
    
    # ------------------ RACK OPERATIONS ------------------
    def add_rack(self):
        dlg = RackDialog(parent=self)
        if dlg.exec_():
            self.racks.append(dlg.get_data())
            self.draw()

    def edit_rack(self, rack):
        # Open the dialog to edit a specific rack (without selecting from a list)
        dlg = RackDialog(rack, parent=self)
        if dlg.exec_():
            dlg.get_data()   # RackDialog updates the rack object itself
            self.draw()

    def delete_rack(self, rack):
        if QMessageBox.question(self, QCoreApplication.translate("MainWindow", "Deleting"),
                                QCoreApplication.translate("MainWindow", "Delete rack {0} and all equipment within it?").format(rack.name),) != QMessageBox.Yes:
            return
        # remove connections involving devices of this rack
        names = {id(s) for s in rack.devices}
        self.connections = [
            c for c in self.connections
            if id(c.s1) not in names and id(c.s2) not in names
        ]
        self.racks.remove(rack)
        self.draw()

    # ------------------ DEVICE OPERATIONS ------------------
    def add_device(self):
        if not self.racks:
            QMessageBox.warning(self, QCoreApplication.translate("MainWindow", "Error"), QCoreApplication.translate("MainWindow", "First, create a rack"))
            return
        dlg = DeviceDialog(self.racks, parent=self, protocols=list(self.protocol_apps.keys()))
        if not dlg.exec_():
            return
        device = dlg.get_data()
        rack = next((r for r in self.racks if r.name == device.rack_name), None)
        if not rack:
            QMessageBox.warning(self, QCoreApplication.translate("MainWindow", "Error"),
                                QCoreApplication.translate("MainWindow", "Rack {0} not found").format(device.rack_name))
            return
        rack.devices.append(device)
        self.draw()
        self.start_monitor()

    # Try to merge with the previous function to avoid duplicating the same functionality
    def add_device_to_rack(self, rack):
        # Add a device directly to the specified rack (with preselection in the dialog)
        dlg = DeviceDialog(self.racks, parent=self, initial_rack=rack, protocols=list(self.protocol_apps.keys()))
        if not dlg.exec_():
            return
        device = dlg.get_data()
        target = next((r for r in self.racks if r.name == device.rack_name), None)
        if not target:
            QMessageBox.warning(self, QCoreApplication.translate("MainWindow", "Error"),
                                QCoreApplication.translate("MainWindow", "Rack {0} not found").format(device.rack_name))
            return
        target.devices.append(device)
        self.draw()
        self.start_monitor()

    def edit_device(self, device):
        rack = self._rack_of(device)
        if not rack:
            return
        dlg = DeviceDialog(self.racks, device=device, parent=self, protocols=list(self.protocol_apps.keys()))
        if not dlg.exec_():
            return
        new_data = dlg.get_data()
        new_rack = next((r for r in self.racks if r.name == new_data.rack_name), None)
        if not new_rack:
            QMessageBox.warning(self, QCoreApplication.translate("MainWindow", "Error"),
                                QCoreApplication.translate("MainWindow", "Rack {0} not found").format(new_data.rack_name))
            return

        if new_rack is not rack:
            rack.devices.remove(device)
            new_rack.devices.append(device)

        # update the object itself — connections remain valid
        device.name = new_data.name
        device.position = new_data.position
        device.size = new_data.size
        device.rack_name = new_data.rack_name
        device.lan_ports = new_data.lan_ports
        device.san_ports = new_data.san_ports
        device.interfaces = new_data.interfaces
        device.comment = new_data.comment

        self.draw()
        self.start_monitor()

    def delete_device(self, device):
        if QMessageBox.question(self, QCoreApplication.translate("MainWindow", "Deleting"),
                                QCoreApplication.translate("MainWindow", "Delete device {0}?").format(device.name)) != QMessageBox.Yes:
            return

        # Work with the highlight frame of the device being deleted
        item = self.device_items.get(id(device))
        if item is not None:
            item.clear_highlights()

        for r in self.racks:
            if device in r.devices:
                r.devices.remove(device)
                break
        self.connections = [
            c for c in self.connections
            if c.s1 is not device and c.s2 is not device
        ]

        # Hide the tooltip if it was from this device
        if self._tooltip_popup is not None and self._tooltip_popup.text() == (device.comment or "").strip():
            self.hide_device_tooltip()

        self.draw()

    def _rack_of(self, device):
        for r in self.racks:
            if device in r.devices:
                return r
        return None

    def nearest_rack_for_x(self, x):
        # Return (rack, left X coordinate) for the rack nearest to x
        if not self.racks:
            return None, 0
        best = None
        best_dist = None
        best_x = 0
        for i, rack in enumerate(self.racks):
            rx = RACK_LEFT_MARGIN + i * RACK_COLUMN_STEP
            center = rx + RACK_WIDTH / 2
            d = abs(x - center)
            if best_dist is None or d < best_dist:
                best_dist = d
                best = rack
                best_x = rx
        return best, best_x

    def reassign_device_to_rack(self, device, target_rack):
        # Move the device to another rack without redrawing the scene; visually the item is already in the right place — it is enough to update membership in the lists and rack_name.
        old_rack = self._rack_of(device)
        if old_rack is target_rack:
            return
        if old_rack is not None:
            old_rack.devices.remove(device)
        device.rack_name = target_rack.name
        target_rack.devices.append(device)

        # Sync the X cache of the graphics item
        item = self.device_items.get(id(device))
        if item is not None:
            try:
                idx = self.racks.index(target_rack)
                item.rack_x = RACK_LEFT_MARGIN + idx * RACK_COLUMN_STEP
            except ValueError:
                pass

        self.update_statusbar()

    # ------------------ CONNECTION OPERATIONS ------------------
    def add_connection(self):
        devices = [s for r in self.racks for s in r.devices]
        if len(devices) < 2:
            QMessageBox.warning(self, QCoreApplication.translate("MainWindow", "Error"), QCoreApplication.translate("MainWindow", "A minimum of 2 devices is required"))
            return
        dlg = ConnectionDialog(devices, self.connections, parent=self)
        if not dlg.exec_():
            return
        conn = dlg.get_data(devices)
        if not conn:
            QMessageBox.warning(self, QCoreApplication.translate("MainWindow", "Error"), QCoreApplication.translate("MainWindow", "Select two different devices that have available ports of the required type"))
            return
        self.connections.append(conn)
        self.draw()

    # ----------------- FRAMES OF CONNECTED DEVICES ----------------------
    def on_selection_changed(self):
        # Guard against being called on an already deleted scene
        try:
            if sip.isdeleted(self.scene):
                return
        except RuntimeError:
            return
        
        # Remove all highlights from all devices
        # Some items may have already been deleted by Qt (e.g., during scene.clear()), so check via sip.isdeleted and catch RuntimeError
        for item in list(self.device_items.values()):
            try:
                if sip.isdeleted(item):
                    continue
                item.clear_highlights()
            except RuntimeError:
                continue

        # For each selected device, highlight its neighbors along the connections
        for item in self.scene.selectedItems():
            if not isinstance(item, DeviceItem):
                continue
            try:
                if sip.isdeleted(item):
                    continue
            except RuntimeError:
                continue

            device = item.device
            for c in self.connections:
                if c.s1 is device:
                    neighbor = c.s2
                elif c.s2 is device:
                    neighbor = c.s1
                else:
                    continue

                neighbor_item = self.device_items.get(id(neighbor))
                if neighbor_item is None:
                    continue
                try:
                    if sip.isdeleted(neighbor_item):
                        continue
                except RuntimeError:
                    continue

                if c.conn_type == "LAN":
                    neighbor_item.add_highlight(QColor("#0078ff"))     # blue
                else:
                    neighbor_item.add_highlight(QColor("#c800c8"))     # purple

        # Show connections of the selected device, hide others. If there is no selection, update_connections will simply clear all animated connections
        self.update_connections()

    # ------------------ XML FILE OPERATIONS ------------------
    def save_xml(self):
        root = ET.Element("datacenter")

        for rack in self.racks:
            rack_el = ET.SubElement(root, "rack", {
                "name": rack.name,
                "location": rack.location,
                "size": str(rack.size),
                "comment": rack.comment,
            })

            for s in rack.devices:
                dev_el = ET.SubElement(rack_el, "device", {
                    "name": s.name,
                    "position": str(s.position),
                    "size": str(s.size),
                    "comment": s.comment,
                })

                lan_el = ET.SubElement(dev_el, "lan_ports")
                for p in s.lan_ports:
                    ET.SubElement(lan_el, "port").text = p

                san_el = ET.SubElement(dev_el, "san_ports")
                for p in s.san_ports:
                    ET.SubElement(san_el, "port").text = p

                iface_el = ET.SubElement(dev_el, "interfaces")
                for name, proto, ip, port in s.interfaces:
                    ET.SubElement(iface_el, "interface", {
                        "name": name,
                        "proto": proto,
                        "ip": ip,
                        "port": port,
                    })

        conn_el = ET.SubElement(root, "connections")
        for c in self.connections:
            ET.SubElement(conn_el, "connection", {
                "from": c.s1.name,
                "to": c.s2.name,
                "type": c.conn_type,
                "port1": c.port1,
                "port2": c.port2,
            })

        # Save application settings
        settings_el = ET.SubElement(root, "settings")
        # Here the telnet_timeout option
        ET.SubElement(settings_el, "telnet_timeout").text = str(self.telnet_timeout)
        # Here the UI language
        ET.SubElement(settings_el, "language").text = self._current_lang
        # Here the monitoring state (on/off)
        ET.SubElement(settings_el, "monitor_running").text = "1" if self._monitor_running else "0"
        # Here all protocol applications
        protocols_el = ET.SubElement(settings_el, "protocol_apps")
        for proto, app_path in self.protocol_apps.items():
            port_val = self.default_ports.get(proto, "")
            ET.SubElement(protocols_el, "protocol", {
                "name": proto,
                "path": app_path or "",
                "port": str(port_val) if port_val not in ("", None) else "",
            })

        path, _ = QFileDialog.getSaveFileName(self, QCoreApplication.translate("MainWindow", "Save"), os.path.dirname(os.path.abspath(__file__)), "XML (*.xml)")
        if not path:
            return
        self._indent(root)
        ET.ElementTree(root).write(path, encoding="utf-8", xml_declaration=True)
        self.statusBar().showMessage(QCoreApplication.translate("MainWindow", "Saved to: {0}").format(path), 6000)  # 6 seconds

    def _indent(self, elem, level=0):
        # Neat pretty-print without minidom
        i = "\n" + level * "  "
        if len(elem):
            if not elem.text or not elem.text.strip():
                elem.text = i + "  "
            for e in elem:
                self._indent(e, level + 1)
            if not elem[-1].tail or not elem[-1].tail.strip():
                elem[-1].tail = i
        if level and (not elem.tail or not elem.tail.strip()):
            elem.tail = i

    def auto_load_config(self):
        # Auto-load the easyrackview.xml configuration on application startup.
        base_dir = os.path.dirname(sys.executable) if getattr(sys, "frozen", False) else os.path.dirname(os.path.abspath(__file__))
        path = os.path.join(base_dir, "easyrackview.xml")

        # The file does not exist — just start with an empty configuration
        if not os.path.isfile(path):
            return

        try:
            self.load_xml(path)
        except Exception as e:
            QMessageBox.warning(
                self, QCoreApplication.translate("MainWindow", "Error"),
                QCoreApplication.translate("MainWindow", "Failed to load configuration:\n{0}\n\n{1}").format(path, e)
            )

    def load_xml(self, path=None):
        # If no path is given - open a dialog. If a path is given (e.g., from auto_load_config) - work without a dialog
        if path is None:
            path, _ = QFileDialog.getOpenFileName(self, QCoreApplication.translate("MainWindow", "Open"), os.path.dirname(os.path.abspath(__file__)), "XML (*.xml)")
        if not path:
            return

        tree = ET.parse(path)
        root = tree.getroot()

        self.racks.clear()
        self.connections.clear()
        device_map = {}

        for rack_el in root.findall("rack"):
            rack = Rack(
                rack_el.get("name", ""),
                rack_el.get("location", ""),
                int(rack_el.get("size", "42")),
                rack_el.get("comment", ""),
            )

            for dev_el in rack_el.findall("device"):
                s = Device(
                    dev_el.get("name", ""),
                    int(dev_el.get("position", "1")),
                    int(dev_el.get("size", "1")),
                )
                s.rack_name = rack.name
                s.comment = dev_el.get("comment", "")

                lan_el = dev_el.find("lan_ports")
                if lan_el is not None:
                    s.lan_ports = [(p.text or "").strip()
                                   for p in lan_el.findall("port")
                                   if p.text and p.text.strip()]

                san_el = dev_el.find("san_ports")
                if san_el is not None:
                    s.san_ports = [(p.text or "").strip()
                                   for p in san_el.findall("port")
                                   if p.text and p.text.strip()]

                iface_el = dev_el.find("interfaces")
                if iface_el is not None:
                    for i_el in iface_el.findall("interface"):
                        s.interfaces.append((
                            i_el.get("name", ""),
                            i_el.get("proto", ""),
                            i_el.get("ip", ""),
                            i_el.get("port", ""),
                        ))

                rack.devices.append(s)
                device_map[s.name] = s

            self.racks.append(rack)

        conns_el = root.find("connections")
        if conns_el is not None:
            for conn_el in conns_el.findall("connection"):
                s1 = device_map.get(conn_el.get("from"))
                s2 = device_map.get(conn_el.get("to"))
                if s1 and s2:
                    self.connections.append(Connection(
                        s1, s2,
                        conn_type=conn_el.get("type", "LAN"),
                        port1=conn_el.get("port1", ""),
                        port2=conn_el.get("port2", ""),
                    ))

        # Restore application settings from the XML file
        # Protocols are always taken from the config: if there is no <settings> section - the list remains empty
        settings_el = root.find("settings")
        self.protocol_apps = {}
        self.default_ports = {}
        if settings_el is not None:
            pt_el = settings_el.find("telnet_timeout")
            if pt_el is not None and pt_el.text:
                try:
                    self.telnet_timeout = int(pt_el.text)
                except ValueError:
                    pass
            lang_el = settings_el.find("language")
            if lang_el is not None and lang_el.text in ("en", "ru"):
                self._current_lang = lang_el.text
                # Apply the language after loading (but change_language calls retranslate_ui, which recreates the menu — it is better to call it at the end of load_xml, after draw())

            mon_el = settings_el.find("monitor_running")
            if mon_el is not None and mon_el.text in ("0", "1"):
                self._restore_monitor_running = (mon_el.text == "1")
            else:
                self._restore_monitor_running = None

            protocols_el = settings_el.find("protocol_apps")
            if protocols_el is not None:
                for p_el in protocols_el.findall("protocol"):
                    name = p_el.get("name", "").strip()
                    app_path = p_el.get("path", "")
                    port_str = p_el.get("port", "")
                    if not name:
                        continue

                    self.protocol_apps[name] = app_path
                    try:
                        port_int = int(port_str)
                        if 0 < port_int < 65536:
                            self.default_ports[name] = port_int
                    except (TypeError, ValueError):
                        pass

        # Draw the loaded scheme
        self.draw()
        # Show a message in the statusbar for 6 seconds
        self.statusBar().showMessage(QCoreApplication.translate("MainWindow", "Loaded from: {0}").format(path), 6000)
        # Start monitoring if the config has at least one device with an IP address and monitoring was enabled in the saved config (or if there is no saved flag at all — keep the old behavior: start)
        if self._restore_monitor_running is False:
            self.stop_monitor()
        else:
            self.start_monitor()
        self._restore_monitor_running = None

        if self._current_lang != "en":
            self.change_language(self._current_lang)

    # ------------------ SETTINGS MENU OPERATIONS ------------------
    # Protocol settings
    def edit_protocols(self):
        protocold = ProtocolDialog(self.protocol_apps, self.default_ports, parent=self)
        if not protocold.exec_():
            return
        self.protocol_apps, self.default_ports = protocold.get_data()

    # Telnet timeout settings
    def set_telnet_timeout(self):
        val, ok = QInputDialog.getInt(self, QCoreApplication.translate("MainWindow", "Telnet timeout"),
                                      QCoreApplication.translate("MainWindow", "Timeout, sec:"),
                                      self.telnet_timeout, 1, 60)
        if ok:
            self.telnet_timeout = val

    # Language selection dialog
    def choose_language(self):
        items = ["English", "Русский"]
        cur = 0 if getattr(self, "_current_lang", "en") == "en" else 1
        choice, ok = QInputDialog.getItem(
            self,
            QCoreApplication.translate("MainWindow", "Languange"),
            QCoreApplication.translate("MainWindow", "Select language"),
            items, cur, False
        )
        if not ok:
            return
        lang = "ru" if choice == "Русский" else "en"
        self.change_language(lang)

    # About
    def about(self):
        QMessageBox.about(
            self,
            QCoreApplication.translate("MainWindow", "About"),
            QCoreApplication.translate("MainWindow",
                "<h3>EasyRackView</h3>"
                "<p>Version {0}</p>"
                "<p>Program for monitoring the status of racks and devices.</p>"
                "<p>Author: Insector with support from DeepSeek</p>"
            ).format("0.1")
        )

    # Switch the UI language
    def change_language(self, lang):
        app = QApplication.instance()

        # Remove the old translator if it was installed
        if self._translator is not None:
            app.removeTranslator(self._translator)
            self._translator = None

        # lang == "" means returning to the original language (English)
        if lang and lang != "en":
            translator = QTranslator(app)
            qm_path = os.path.join(
                os.path.dirname(os.path.abspath(__file__)),
                f"easyrackview_{lang}.qm"
            )
            if translator.load(qm_path):
                app.installTranslator(translator)
                self._translator = translator

        # Explicitly trigger a redraw of the texts.
        # Formally Qt sends QEvent.LanguageChange, but if changeEvent
        # is not overridden — the widgets will not update. So we call directly.
        self.retranslate_ui()
        self._current_lang = lang if lang else "en"

    # Reset all UI texts after a language change
    def retranslate_ui(self):
        # --- Menu ---
        # The easiest is to recreate the menu entirely: create_menu() builds it
        # from scratch using translate() and picks up the new language.
        self.menuBar().clear()
        self.create_menu()

        # --- Statusbar ---
        self.status_label.setText(
            QCoreApplication.translate("MainWindow", "Working")
        )
        self.racks_label.setText(
            QCoreApplication.translate("MainWindow", "Racks") + ": " + str(len(self.racks))
        )
        self.devices_label.setText(
            QCoreApplication.translate("MainWindow", "Devices") + ": " + str(sum(len(r.devices) for r in self.racks))
        )
        # monitor_label depends on the current monitoring state
        if self._monitor_running:
            self.monitor_label.setText(
                QCoreApplication.translate("MainWindow", "Monitoring") + ": " + QCoreApplication.translate("MainWindow", "on")
            )
        else:
            self.monitor_label.setText(
                QCoreApplication.translate("MainWindow", "Monitoring") + ": " + QCoreApplication.translate("MainWindow", "off")
            )

        # --- IP statistics (if monitoring has already been started) ---
        st = self._ip_stats
        if st["total"] > 0:
            self.status_label.setText(
                QCoreApplication.translate("MainWindow", "Addresses") + ": " + str(st["total"]) + " " + QCoreApplication.translate("MainWindow", "Active") + ": " + str(st["ok"])
            )
        else:
            self.status_label.setText(
                QCoreApplication.translate("MainWindow", "Working")
            )

    # ------------------ RENDERING ------------------
    
    def draw(self):
        # Disable reaction to selection change while rebuilding the scene, otherwise scene.clear() will call on_selection_changed on items being deleted.
        try:
            self.scene.selectionChanged.disconnect(self.on_selection_changed)
        except TypeError:
            pass  # already disconnected

        # Remove highlights from existing items so that after scene.clear() there are no dangling references
        try:
            for item in list(self.device_items.values()):
                try:
                    if sip.isdeleted(item):
                        continue
                    item.clear_highlights()
                except RuntimeError:
                    continue

            # Remove old connections from the scene
            for a in self.animated_connections:
                a.clear()
            self.animated_connections.clear()

            self.scene.clear()
            self.device_items.clear()

            for i, rack in enumerate(self.racks):
                # The left margin for the first rack plus subsequent racks are added up
                x = RACK_LEFT_MARGIN + i * RACK_COLUMN_STEP
                rack_height = rack.size * UNIT_PX
                rack_bottom = RACK_TOP_Y + RACK_WIDTH_MAX * UNIT_PX

                # Rack body: right by x pixels horizontally, down by rack_top_y plus all the rest pixels vertically, right by RACK_WIDTH pixels, down by rack_height pixels; then the outline color and fill color
                self.scene.addRect(x, RACK_TOP_Y + RACK_WIDTH_MAX * UNIT_PX - rack_height, RACK_WIDTH, rack_height,
                                QPen(Qt.black), QBrush(QColor("#3c3c3c")))

                # unit markings
                for u in range(rack.size + 1):
                    y = rack_bottom - u * UNIT_PX
                    self.scene.addLine(x, y, x + RACK_WIDTH, y,
                                    QPen(QColor("#646464")))

                # Top label (clickable — right click opens the menu)
                name_item = RackNameItem(rack, self)
                name_item.setDefaultTextColor(Qt.black)
                name_item.setPos(x, RACK_TOP_Y + RACK_WIDTH_MAX * UNIT_PX - rack_height - 25)
                self.scene.addItem(name_item)
                # Bottom label
                loc_item = self.scene.addText(rack.location)
                loc_item.setDefaultTextColor(Qt.lightGray)
                loc_item.setPos(x, rack_bottom + 5)

                # devices
                for s in rack.devices:
                    s.rack_name = rack.name
                    item = DeviceItem(s, x, rack_bottom, self)

                    top_y = item._top_y_for_position(s.position)
                    target_pos = QPointF(x, top_y)
                    item._last_valid_pos = target_pos

                    self.scene.addItem(item)
                    item.setPos(target_pos)

                    self.device_items[id(s)] = item

            self.update_connections()
            self.update_statusbar()

        finally:
            # Be sure to reconnect, even if an exception occurred above
            self.scene.selectionChanged.connect(self.on_selection_changed)

    def update_connections(self):
        # Determine the set of ids of selected devices. If nothing is selected — do not show connections
        selected_ids = set()
        try:
            if not sip.isdeleted(self.scene):
                for item in self.scene.selectedItems():
                    if not isinstance(item, DeviceItem):
                        continue
                    try:
                        if sip.isdeleted(item):
                            continue
                    except RuntimeError:
                        continue
                    selected_ids.add(id(item.device))
        except RuntimeError:
            pass

        # Save animation progress so dots do not "jump" to the start of the path on selection change
        saved = {}
        for a in self.animated_connections:
            key = (id(a.item1.device), id(a.item2.device), a.conn_type)
            saved[key] = a.progress
            a.clear()
        self.animated_connections.clear()

        # No selection — show nothing and do not animate.
        if not selected_ids:
            return

        # Create animated connections only for those links where at least one end is the selected device
        for c in self.connections:
            if id(c.s1) not in selected_ids and id(c.s2) not in selected_ids:
                continue
            item1 = self.device_items.get(id(c.s1))
            item2 = self.device_items.get(id(c.s2))
            if item1 and item2:
                a = AnimatedConnection(self.scene, item1, item2, c.conn_type)
                a.progress = saved.get((id(c.s1), id(c.s2), c.conn_type), 0)
                # Draw immediately so we do not wait for the first timer tick
                a.update()
                self.animated_connections.append(a)

    def animate(self):
        for a in self.animated_connections:
            a.update()

    # ------------------ TELNET ------------------
    def telnet_all(self):
        # Start one cycle of checking all unique endpoints (ip, port). If for some reason the previous worker is still alive - do not start a new one
        if self.telnet_worker is not None and self.telnet_worker.isRunning():
            return

        ip_data = self._collect_unique_ips()
        self._ip_data = ip_data
        current_ips = set(ip_data.keys())

        # Clean _port_state from disappeared IPs and ports
        for key in list(self._port_state.keys()):
            ip, port = key
            if ip not in current_ips or port not in ip_data[ip]["ports"]:
                del self._port_state[key]

        # Clean _ip_state from disappeared IPs; if an IP was active — decrement ok
        for ip in list(self._ip_state.keys()):
            if ip not in current_ips:
                if self._ip_state[ip] is True:
                    self._ip_stats["ok"] -= 1
                del self._ip_state[ip]

        # Total count — number of unique IPs
        self._ip_stats["total"] = len(ip_data)
        self.status_label.setText(
            QCoreApplication.translate("MainWindow", "Addresses") + ": " + str(self._ip_stats["total"]) + " " + QCoreApplication.translate("MainWindow", "Active") + ": " + str(self._ip_stats["ok"])
        )

        # Prepare the endpoint list for TelnetWorker: all pairs (ip, port)
        endpoints = []
        for ip, entry in ip_data.items():
            for port in entry["ports"]:
                endpoints.append((ip, port))

        if not endpoints:
            return

        worker = TelnetWorker(endpoints, self.telnet_timeout)
        worker.result.connect(self.update_status)
        worker.finished.connect(self._on_telnet_worker_finished)
        self.telnet_worker = worker
        worker.start()

    def _on_telnet_worker_finished(self):
        # sender() — the worker whose finished signal arrived.
        worker = self.sender()

        # Clear the reference only if it is the same worker as the one currently in the field.
        # Then Python no longer holds it, and the C++ object will be deleted by deleteLater.
        if worker is self.telnet_worker:
            self.telnet_worker = None

        if worker is not None:
            worker.deleteLater()

        # Start the next cycle if monitoring is still enabled
        if self._monitor_running:
            self.telnet_all()
        
    def _collect_unique_ips(self):
        # Collect IPs and the devices/ports associated with them:
        #   ip_data[ip] = {"devices": [Device,...], "ports": {port_int,...}}
        ip_data = {}
        for r in self.racks:
            for s in r.devices:
                for name, proto, ip, port in s.interfaces:
                    ip = (ip or "").strip()
                    if not ip:
                        continue
                    real_port = _resolve_port(proto, port, self.default_ports)
                    if real_port is None:
                        continue
                    entry = ip_data.setdefault(ip, {"devices": [], "ports": set()})
                    if s not in entry["devices"]:
                        entry["devices"].append(s)
                    entry["ports"].add(real_port)
        return ip_data

    def update_status(self, ip, port, ok):
        key = (ip, int(port))
        self._port_state[key] = bool(ok)

        # Update the visual state of all devices with this IP
        for dev in self._ip_data.get(ip, {}).get("devices", []):
            item = self.device_items.get(id(dev))
            if item:
                item.set_ip_port_status(ip, port, ok)

        # Recompute the derived IP status: active if at least one port is True
        ports_for_ip = self._ip_data.get(ip, {}).get("ports", set())
        if not ports_for_ip:
            return

        states = [self._port_state.get((ip, p)) for p in ports_for_ip]
        if any(s is True for s in states):
            new_state = True
        elif all(s is not None for s in states):
            new_state = False
        else:
            # Not all ports of this IP have been checked yet - the status is still unknown
            new_state = None

        # Count only a change in the state of this IP. old_state - what was known about it before this check
        old_state = self._ip_state.get(ip)
        
        if new_state is not None:
            if old_state is None:
                if new_state:
                    self._ip_stats["ok"] += 1        
            elif old_state != new_state:
                # The state has changed
                if new_state:
                    self._ip_stats["ok"] += 1
                else:
                    self._ip_stats["ok"] -= 1
            # if old == new — do nothing
            self._ip_state[ip] = new_state

        st = self._ip_stats
        self.status_label.setText(
            QCoreApplication.translate("MainWindow", "Addresses") + ": " + str(self._ip_stats["total"]) + " " + QCoreApplication.translate("MainWindow", "Active") + ": " + str(self._ip_stats["ok"])
        )

    # Start Telnet and mark it in the status bar
    def start_monitor(self):
        self._monitor_running = True
        self.monitor_label.setText(QCoreApplication.translate("MainWindow", "Monitoring") + ": " + QCoreApplication.translate("MainWindow", "on"))

        # If the worker is already running — do not interfere with the cycle
        if self.telnet_worker is not None and self.telnet_worker.isRunning():
            return
        # Check that at least one IP address is present on the devices
        has_ip = any(s.interfaces for r in self.racks for s in r.devices)
        if has_ip:
            # If there is one - start monitoring
            self.telnet_all()
    # Stop Telnet and mark it in the status bar
    def stop_monitor(self):
        self._monitor_running = False
        self.monitor_label.setText(QCoreApplication.translate("MainWindow", "Monitoring") + ": " + QCoreApplication.translate("MainWindow", "off"))

        # If the worker is currently running — ask it to stop. Interruption will occur between checking the next endpoint (ip, port)
        if self.telnet_worker is not None:
            try:
                self.telnet_worker.stop()
            except RuntimeError:
                pass

    # Exit the application. This function is also handled when closing via the X button
    def closeEvent(self, event):
        
        # Try to stop the animation timer
        try:
            self.anim_timer.stop()
        except RuntimeError:
            pass

        # Try to disconnect the selection signal - otherwise, when the scene is deleted, it will fire into on_selection_changed and the scene will already be dead
        try:
            self.scene.selectionChanged.disconnect(self.on_selection_changed)
        except (TypeError, RuntimeError):
            pass

        # Stop the worker if it is running
        if self.telnet_worker is not None:
            try:
                self.telnet_worker.stop()
            except RuntimeError:
                pass
            try:
                if self.telnet_worker.isRunning():
                    if not self.telnet_worker.wait(3000):
                        self.telnet_worker.terminate()
                        self.telnet_worker.wait(500)
            except RuntimeError:
                pass
            self.telnet_worker = None

        # Remove the popup tooltip
        self.hide_device_tooltip()
        event.accept()

# ------------------ ПОЕХАЛИ! ------------------
if __name__ == "__main__":
    # So that Windows uses the application icon on the taskbar
    try:
        ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID("rack.monitor.app")
    except Exception:
        pass

    app = QApplication(sys.argv)
    window = MainWindow()
    window.show()
    sys.exit(app.exec_())
