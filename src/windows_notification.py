"""Shows Windows notifications, with nothing but Windows' own functions.

They stay in the notification centre after the pop-up is gone. Windows wants to know who sends them,
so the plugin registers a name in the current user's part of the registry.
"""
import logging
import queue
import sys
import threading
import uuid
from typing import Optional
from xml.sax.saxutils import escape

logger = logging.getLogger(__name__)

APP_ID = "melcom.GalaxySteamPlugin"
APP_NAME = "Steam in GOG Galaxy"
REGISTRY_KEY = rf"Software\Classes\AppUserModelId\{APP_ID}"

# Windows' answers to whether it will show our notifications
SETTINGS = {
    -1: "not set up yet",
    0: "enabled",
    1: "switched off for this app in Windows' settings",
    2: "switched off for all apps in Windows' settings",
    3: "switched off by a group policy",
    4: "not allowed by the app's manifest",
}


def is_supported() -> bool:
    return sys.platform == "win32"


def to_xml(text: str, warning: bool) -> str:
    """The first sentence becomes the heading."""
    heading, separator, rest = text.partition(". ")
    lines = [heading + "." if separator else heading, rest]
    content = "".join(f"<text>{escape(line)}</text>" for line in lines if line)
    sound = "" if warning else '<audio silent="true"/>'
    return f'<toast><visual><binding template="ToastGeneric">{content}</binding></visual>{sound}</toast>'


class WindowsNotifier:
    def __init__(self):
        self._messages: queue.Queue = queue.Queue()
        self._thread: Optional[threading.Thread] = None

    def show(self, text: str, warning: bool = False):
        """Returns at once. The messages are shown by a thread of their own."""
        if not is_supported():
            return
        if self._thread is None:
            self._thread = threading.Thread(target=self._run, name="notifications", daemon=True)
            self._thread.start()
        self._messages.put((text, warning))

    def close(self):
        if self._thread is not None:
            self._messages.put(None)
            self._thread.join(2)
            self._thread = None

    def _run(self):
        try:
            import winreg
            with winreg.CreateKey(winreg.HKEY_CURRENT_USER, REGISTRY_KEY) as key:
                winreg.SetValueEx(key, "DisplayName", 0, winreg.REG_SZ, APP_NAME)
            toasts = Toasts()
        except Exception:
            logger.exception("Cannot use Windows notifications")
            return
        while (message := self._messages.get()) is not None:
            try:
                setting = toasts.show(to_xml(*message))
                logger.info("Sent a notification. Windows says they are %s", SETTINGS.get(setting, setting))
            except Exception:
                logger.exception("Cannot show a notification")


class Toasts:
    """The few calls of the Windows Runtime that a notification takes. Use it on one thread only."""

    # position of each method in its interface's table, after the 6 that all interfaces have
    _MANAGER = "50ac103f-d235-4598-bbef-98fe4d1a3ad4"
    _CREATE_NOTIFIER = 7
    _NOTIFIER_SHOW, _NOTIFIER_SETTING = 6, 8
    _FACTORY = "04124b20-82c6-4229-b109-fd9ed4662b53"
    _CREATE_TOAST = 6
    _XML_DOCUMENT = "f7f3a506-1e87-42d6-bcfb-b8c809fa5494"
    _XML_IO = "6cd0e74e-ee65-4489-9ebf-ca43e87ba637"
    _LOAD_XML = 6

    def __init__(self):
        import ctypes
        self._ctypes = ctypes
        self._pointer = pointer = ctypes.c_void_p
        # oledll raises OSError for every failed call
        self._combase = combase = ctypes.OleDLL("combase")
        combase.WindowsCreateString.argtypes = [ctypes.c_wchar_p, ctypes.c_uint32, ctypes.POINTER(pointer)]
        combase.WindowsDeleteString.argtypes = [pointer]
        combase.RoGetActivationFactory.argtypes = [pointer, ctypes.c_char_p, ctypes.POINTER(pointer)]
        combase.RoActivateInstance.argtypes = [pointer, ctypes.POINTER(pointer)]
        combase.RoInitialize(1)  # multithreaded, so that no window messages have to be handled

        manager = self.factory("Windows.UI.Notifications.ToastNotificationManager", self._MANAGER)
        self._notifier = self.get(manager, self._CREATE_NOTIFIER, APP_ID)
        self.release(manager)
        self._factory = self.factory("Windows.UI.Notifications.ToastNotification", self._FACTORY)

    def show(self, xml: str) -> int:
        """Returns whether Windows is set to show it, as listed in SETTINGS."""
        name = self._string("Windows.Data.Xml.Dom.XmlDocument")
        instance = self._pointer()
        try:
            self._combase.RoActivateInstance(name, self._ctypes.byref(instance))
        finally:
            self._combase.WindowsDeleteString(name)
        loader = self.query(instance, self._XML_IO)
        self.call(loader, self._LOAD_XML, xml)
        document = self.query(instance, self._XML_DOCUMENT)
        toast = self.get(self._factory, self._CREATE_TOAST, document)
        self.call(self._notifier, self._NOTIFIER_SHOW, toast)
        setting = self._ctypes.c_int(-1)
        try:
            self.call(self._notifier, self._NOTIFIER_SETTING, self._ctypes.byref(setting))
        except OSError:
            pass  # Windows doesn't know an app until its first notification has arrived
        for item in (toast, document, loader, instance):
            self.release(item)
        return setting.value

    def _string(self, text: str):
        string = self._pointer()
        self._combase.WindowsCreateString(text, len(text.encode("utf-16-le")) // 2, self._ctypes.byref(string))
        return string

    def factory(self, class_name: str, interface: str):
        name, result = self._string(class_name), self._pointer()
        try:
            self._combase.RoGetActivationFactory(name, uuid.UUID(interface).bytes_le, self._ctypes.byref(result))
        finally:
            self._combase.WindowsDeleteString(name)
        return result

    def call(self, item, method: int, *args):
        """Call a method by its position. Texts are converted, everything else has to be a pointer."""
        ctypes, pointer = self._ctypes, self._pointer
        table = ctypes.cast(item, ctypes.POINTER(ctypes.POINTER(pointer))).contents
        function = ctypes.WINFUNCTYPE(ctypes.HRESULT, pointer, *[pointer] * len(args))(table[method])
        strings = {i: self._string(arg) for i, arg in enumerate(args) if isinstance(arg, str)}
        try:
            function(item, *(strings[i] if i in strings else ctypes.cast(arg, pointer)
                             for i, arg in enumerate(args)))
        finally:
            for string in strings.values():
                self._combase.WindowsDeleteString(string)

    def get(self, item, method: int, *args):
        """Call a method that returns an object."""
        result = self._pointer()
        self.call(item, method, *args, self._ctypes.byref(result))
        return result

    def query(self, item, interface: str):
        return self.get(item, 0, self._ctypes.c_char_p(uuid.UUID(interface).bytes_le))

    def release(self, item):
        table = self._ctypes.cast(item, self._ctypes.POINTER(self._ctypes.POINTER(self._pointer))).contents
        self._ctypes.WINFUNCTYPE(self._ctypes.c_ulong, self._pointer)(table[2])(item)
