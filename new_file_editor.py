import ctypes
import os
from ctypes import wintypes
from urllib.parse import unquote

import pythoncom
import win32com.client
from PyQt6.QtCore import QEvent, QEasingCurve, QPoint, QPropertyAnimation, Qt, QTimer
from PyQt6.QtWidgets import (
    QApplication,
    QLineEdit,
    QPushButton,
    QVBoxLayout,
    QWidget,
    QFrame,
)

_user32 = ctypes.WinDLL("user32", use_last_error=True)
_kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)


class _POINT(ctypes.Structure):
    _fields_ = [("x", ctypes.c_long), ("y", ctypes.c_long)]


class _RECT(ctypes.Structure):
    _fields_ = [
        ("left", ctypes.c_long),
        ("top", ctypes.c_long),
        ("right", ctypes.c_long),
        ("bottom", ctypes.c_long),
    ]


_user32.GetAsyncKeyState.argtypes = [ctypes.c_int]
_user32.GetAsyncKeyState.restype = ctypes.c_short
_user32.GetCursorPos.argtypes = [ctypes.POINTER(_POINT)]
_user32.GetCursorPos.restype = wintypes.BOOL
_user32.GetWindowRect.argtypes = [wintypes.HWND, ctypes.POINTER(_RECT)]
_user32.GetWindowRect.restype = wintypes.BOOL
_user32.GetForegroundWindow.restype = wintypes.HWND
_user32.SetForegroundWindow.argtypes = [wintypes.HWND]
_user32.SetForegroundWindow.restype = wintypes.BOOL
_user32.BringWindowToTop.argtypes = [wintypes.HWND]
_user32.BringWindowToTop.restype = wintypes.BOOL
_user32.SetActiveWindow.argtypes = [wintypes.HWND]
_user32.SetActiveWindow.restype = wintypes.HWND
_user32.SetFocus.argtypes = [wintypes.HWND]
_user32.SetFocus.restype = wintypes.HWND
_user32.GetWindowThreadProcessId.argtypes = [wintypes.HWND, wintypes.LPDWORD]
_user32.GetWindowThreadProcessId.restype = wintypes.DWORD
_user32.AttachThreadInput.argtypes = [wintypes.DWORD, wintypes.DWORD, wintypes.BOOL]
_user32.AttachThreadInput.restype = wintypes.BOOL
_get_dpi_for_window = getattr(_user32, "GetDpiForWindow", None)
if _get_dpi_for_window:
    _get_dpi_for_window.argtypes = [wintypes.HWND]
    _get_dpi_for_window.restype = wintypes.UINT

_kernel32.GetCurrentThreadId.argtypes = []
_kernel32.GetCurrentThreadId.restype = wintypes.DWORD
_kernel32.CreateMutexW.argtypes = [wintypes.LPVOID, wintypes.BOOL, wintypes.LPCWSTR]
_kernel32.CreateMutexW.restype = wintypes.HANDLE
_kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
_kernel32.CloseHandle.restype = wintypes.BOOL

_ERROR_ALREADY_EXISTS = 183

_VK_ESCAPE = 0x1B
_VK_LBUTTON = 0x01
_VK_RBUTTON = 0x02
_VK_MBUTTON = 0x04


def _file_url_to_path(url):
    if not url:
        return ""
    lower = url.lower()
    if not lower.startswith("file:///"):
        return ""
    path = unquote(url[8:])
    path = path.replace("/", "\\")
    if path.startswith("\\\\") or path.startswith("//"):
        return path.replace("/", "\\")
    return path


def _get_foreground_explorer_path():
    hwnd = _user32.GetForegroundWindow()
    if not hwnd:
        return None, None

    pythoncom.CoInitialize()
    try:
        shell = win32com.client.Dispatch("Shell.Application")
        for window in shell.Windows():
            try:
                if int(window.HWND) != int(hwnd):
                    continue

                path = ""
                try:
                    folder = window.Document.Folder
                    path = folder.Self.Path
                except Exception:
                    path = ""

                if not path:
                    try:
                        path = _file_url_to_path(window.LocationURL)
                    except Exception:
                        path = ""

                if path and os.path.isdir(path):
                    return path, hwnd
                return None, None
            except Exception:
                continue
    finally:
        pythoncom.CoUninitialize()

    return None, None


def _acquire_single_instance():
    handle = _kernel32.CreateMutexW(None, True, "new_file_editor_single_instance")
    if not handle:
        return None
    if ctypes.get_last_error() == _ERROR_ALREADY_EXISTS:
        _kernel32.CloseHandle(handle)
        return None
    return handle


def _release_single_instance(handle):
    if handle:
        _kernel32.CloseHandle(handle)


def _get_cursor_pos():
    point = _POINT()
    if not _user32.GetCursorPos(ctypes.byref(point)):
        return None
    return point.x, point.y


def _is_key_down(vk_code):
    return bool(_user32.GetAsyncKeyState(vk_code) & 0x8000)


def _cursor_outside_window(hwnd):
    cursor = _get_cursor_pos()
    if not cursor:
        return False
    rect = _RECT()
    if not _user32.GetWindowRect(hwnd, ctypes.byref(rect)):
        return False
    x, y = cursor
    return not (rect.left <= x <= rect.right and rect.top <= y <= rect.bottom)


def _get_dpi_scale(hwnd):
    if not _get_dpi_for_window:
        return 1.0
    dpi = _get_dpi_for_window(hwnd)
    if not dpi:
        return 1.0
    return dpi / 96.0


def _get_window_center_logical(hwnd):
    rect = _RECT()
    if not _user32.GetWindowRect(hwnd, ctypes.byref(rect)):
        return None
    scale = _get_dpi_scale(hwnd)
    center_x = (rect.left + rect.right) / 2
    center_y = (rect.top + rect.bottom) / 2
    return int(round(center_x / scale)), int(round(center_y / scale))


def _clamp_rect_to_screen(x, y, width, height, screen_rect):
    min_x = screen_rect.x()
    max_x = screen_rect.x() + screen_rect.width() - width
    min_y = screen_rect.y()
    max_y = screen_rect.y() + screen_rect.height() - height
    clamped_x = max(min_x, min(x, max_x))
    clamped_y = max(min_y, min(y, max_y))
    return clamped_x, clamped_y


def _hwnd_value(hwnd):
    value = getattr(hwnd, "value", hwnd)
    if value is None:
        return 0
    return int(value)


def _get_window_thread_id(hwnd):
    hwnd_value = _hwnd_value(hwnd)
    if not hwnd_value:
        return 0
    return _user32.GetWindowThreadProcessId(wintypes.HWND(hwnd_value), None)


def _force_foreground_window(hwnd):
    hwnd_value = _hwnd_value(hwnd)
    if not hwnd_value:
        return False

    hwnd = wintypes.HWND(hwnd_value)
    current_thread = _kernel32.GetCurrentThreadId()
    foreground_hwnd = _user32.GetForegroundWindow()
    thread_ids = []

    for thread_id in (
        _get_window_thread_id(foreground_hwnd),
        _get_window_thread_id(hwnd),
    ):
        if thread_id and thread_id != current_thread and thread_id not in thread_ids:
            thread_ids.append(thread_id)

    attached_threads = []
    try:
        for thread_id in thread_ids:
            if _user32.AttachThreadInput(current_thread, thread_id, True):
                attached_threads.append(thread_id)

        _user32.BringWindowToTop(hwnd)
        _user32.SetActiveWindow(hwnd)
        _user32.SetForegroundWindow(hwnd)
        _user32.SetFocus(hwnd)
    finally:
        for thread_id in reversed(attached_threads):
            _user32.AttachThreadInput(current_thread, thread_id, False)

    return _hwnd_value(_user32.GetForegroundWindow()) == hwnd_value


class ResultWindow(QWidget):
    def __init__(self, target_dir, on_activated=None):
        super().__init__()
        self.setWindowFlags(
            Qt.WindowType.FramelessWindowHint
            | Qt.WindowType.Tool
            | Qt.WindowType.NoDropShadowWindowHint
            | Qt.WindowType.WindowStaysOnTopHint
        )
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, True)
        self._input_margin = 12
        self._corner_radius_base = 28
        self.setFixedWidth(240)
        self.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        self._target_dir = target_dir
        self._target_dir_real = None
        self._target_dir_ready = False
        self._on_activated = on_activated
        self._fade_animation = None
        self._show_animation = None
        self._closing = False
        self._has_activated = False
        self._focus_attempts_left = 0
        self._last_mouse_down = False
        self._last_escape_down = False
        self._poll_timer = QTimer(self)
        self._poll_timer.setInterval(30)
        self._poll_timer.timeout.connect(self._poll_inputs)

        container = QFrame(self)
        container.setObjectName("container")
        self._container = container

        self._input = QLineEdit()
        self._input.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self._input.setStyleSheet(
            "background: transparent; border: none; color: #1a1a1a;"
        )
        self._input.returnPressed.connect(self._handle_submit)

        layout = QVBoxLayout(container)
        layout.setContentsMargins(
            self._input_margin,
            self._input_margin,
            self._input_margin,
            self._input_margin,
        )
        layout.setSpacing(0)
        layout.addWidget(self._input)

        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)
        outer.addWidget(container)
        self.setFixedHeight(self._input.sizeHint().height() + self._input_margin * 2)
        self._apply_container_style()

    def set_on_activated(self, on_activated):
        self._on_activated = on_activated

    def _apply_container_style(self):
        radius = min(self._corner_radius_base, self.height() // 2)
        self._container.setStyleSheet(
            f"#container {{ background-color: #b0b0b0; border-radius: {radius}px; }}"
        )

    def prepare_for_submit(self):
        if self._target_dir_ready:
            return
        self._target_dir_real = os.path.realpath(self._target_dir)
        self._target_dir_ready = os.path.isdir(self._target_dir_real)

    def _handle_submit(self):
        if not self._target_dir_ready:
            self.prepare_for_submit()
        if not self._target_dir_ready:
            return
        name = self._input.text().strip()
        if not name:
            return
        if os.path.isabs(name) or any(ch in name for ch in ("\\", "/")):
            return
        file_path = os.path.join(self._target_dir_real, name)
        try:
            with open(file_path, "a", encoding="utf-8"):
                pass
        except OSError as exc:
            print(f"Failed to create file: {exc}")
            return
        self._fade_and_close()

    def show_and_focus(self):
        if self._closing:
            return
        self.setWindowOpacity(0.0)
        self.show()
        self._focus_attempts_left = 8
        self._force_input_focus()
        self._show_animation = QPropertyAnimation(self, b"windowOpacity")
        self._show_animation.setDuration(90)
        self._show_animation.setStartValue(0.0)
        self._show_animation.setEndValue(1.0)
        self._show_animation.setEasingCurve(QEasingCurve.Type.OutQuad)
        self._show_animation.start()

    def _force_input_focus(self):
        if self._closing:
            return

        self.raise_()
        self.activateWindow()
        _force_foreground_window(int(self.winId()))
        self.setFocus(Qt.FocusReason.ActiveWindowFocusReason)
        self._input.setFocus(Qt.FocusReason.ActiveWindowFocusReason)

        if self._focus_attempts_left <= 0 or self._input.hasFocus():
            return
        self._focus_attempts_left -= 1
        QTimer.singleShot(35, self._force_input_focus)

    def _fade_and_close(self):
        if self._closing:
            return
        self._closing = True
        self.setEnabled(False)
        self._poll_timer.stop()
        self._fade_animation = QPropertyAnimation(self, b"windowOpacity")
        self._fade_animation.setDuration(90)
        self._fade_animation.setStartValue(self.windowOpacity())
        self._fade_animation.setEndValue(0.0)
        self._fade_animation.setEasingCurve(QEasingCurve.Type.OutQuad)
        self._fade_animation.finished.connect(QApplication.instance().quit)
        self._fade_animation.start()

    def _poll_inputs(self):
        if self._closing:
            return

        esc_down = _is_key_down(_VK_ESCAPE)
        if esc_down and not self._last_escape_down:
            self._fade_and_close()
            self._last_escape_down = esc_down
            return
        self._last_escape_down = esc_down

        mouse_down = (
            _is_key_down(_VK_LBUTTON)
            or _is_key_down(_VK_RBUTTON)
            or _is_key_down(_VK_MBUTTON)
        )
        if mouse_down and not self._last_mouse_down:
            if _cursor_outside_window(wintypes.HWND(int(self.winId()))):
                self._fade_and_close()
        self._last_mouse_down = mouse_down

    def showEvent(self, event):
        super().showEvent(event)
        self._poll_timer.start()
        QTimer.singleShot(0, self._force_input_focus)

    def event(self, event):
        if event.type() == QEvent.Type.WindowActivate:
            if not self._has_activated:
                self._has_activated = True
                if self._on_activated:
                    self._on_activated()
                    self._on_activated = None
        elif event.type() == QEvent.Type.WindowDeactivate:
            if self._has_activated:
                self._fade_and_close()
        return super().event(event)

    def closeEvent(self, event):
        if self._closing:
            return super().closeEvent(event)
        event.ignore()
        self._fade_and_close()


class LauncherWindow(QWidget):
    def __init__(self, on_activate):
        super().__init__()
        self._on_activate = on_activate
        self._button_width = 44
        self._button_height = 36
        self._button_radius = 10
        self.setWindowFlags(
            Qt.WindowType.FramelessWindowHint
            | Qt.WindowType.Tool
            | Qt.WindowType.NoDropShadowWindowHint
            | Qt.WindowType.WindowStaysOnTopHint
        )
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, True)
        self.setFixedSize(self._button_width, self._button_height)
        self._fade_animation = None
        self._closing = False
        self._activated = False
        self._last_escape_down = False
        self._last_mouse_down = False
        self._poll_timer = QTimer(self)
        self._poll_timer.setInterval(30)
        self._poll_timer.timeout.connect(self._poll_inputs)

        button = QPushButton("+")
        button.setFixedSize(self._button_width, self._button_height)
        button.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        button.setStyleSheet(
            "QPushButton {"
            " background-color: rgba(176, 176, 176, 178);"
            " border: none;"
            f" border-radius: {self._button_radius}px;"
            " color: #1a1a1a;"
            " font-size: 20px;"
            " font-weight: bold;"
            " padding-top: 0px;"
            " padding-bottom: 4px;"
            " }"
            "QPushButton:hover { background-color: rgba(184, 184, 184, 200); }"
            "QPushButton:pressed { background-color: rgba(168, 168, 168, 220); }"
        )
        button.setCursor(Qt.CursorShape.PointingHandCursor)
        button.clicked.connect(self._handle_activate)

        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(0)
        layout.addWidget(button)

    def _handle_activate(self):
        if self._closing:
            return
        self._activated = True
        self._poll_timer.stop()
        self._on_activate()

    def _fade_and_close(self):
        if self._closing:
            return
        self._closing = True
        self.setEnabled(False)
        self._poll_timer.stop()
        self._fade_animation = QPropertyAnimation(self, b"windowOpacity")
        self._fade_animation.setDuration(90)
        self._fade_animation.setStartValue(self.windowOpacity())
        self._fade_animation.setEndValue(0.0)
        self._fade_animation.setEasingCurve(QEasingCurve.Type.OutQuad)
        self._fade_animation.finished.connect(QApplication.instance().quit)
        self._fade_animation.start()

    def _poll_inputs(self):
        if self._closing:
            return
        esc_down = _is_key_down(_VK_ESCAPE)
        if esc_down and not self._last_escape_down:
            self._fade_and_close()
            self._last_escape_down = esc_down
            return
        self._last_escape_down = esc_down

        mouse_down = (
            _is_key_down(_VK_LBUTTON)
            or _is_key_down(_VK_RBUTTON)
            or _is_key_down(_VK_MBUTTON)
        )
        if mouse_down and not self._last_mouse_down:
            if _cursor_outside_window(wintypes.HWND(int(self.winId()))):
                self._fade_and_close()
        self._last_mouse_down = mouse_down

    def showEvent(self, event):
        super().showEvent(event)
        self._poll_timer.start()

    def closeEvent(self, event):
        if self._activated or self._closing:
            return super().closeEvent(event)
        event.ignore()
        self._fade_and_close()


def main():
    instance_handle = _acquire_single_instance()
    if not instance_handle:
        return

    explorer_path, fg_hwnd = _get_foreground_explorer_path()
    if not explorer_path:
        _release_single_instance(instance_handle)
        return

    app = QApplication([])
    window = ResultWindow(explorer_path)

    if fg_hwnd:
        center = _get_window_center_logical(fg_hwnd)
    else:
        center = None
    if center:
        center_x, center_y = center
        screen = app.screenAt(QPoint(center_x, center_y)) or app.primaryScreen()
        geometry = screen.availableGeometry()
        input_x = center_x - window.width() // 2
        input_y = center_y - window.height() // 2
    else:
        screen = app.primaryScreen()
        geometry = screen.availableGeometry()
        input_x = geometry.x() + (geometry.width() - window.width()) // 2
        input_y = geometry.y() + (geometry.height() - window.height()) // 2
    input_x, input_y = _clamp_rect_to_screen(
        input_x, input_y, window.width(), window.height(), geometry
    )
    window.move(input_x, input_y)

    window.prepare_for_submit()
    window.show_and_focus()

    app.exec()
    _release_single_instance(instance_handle)


if __name__ == "__main__":
    main()
