"""Protects the saved Steam login with what the operating system offers.

On macOS the login is kept in the user's Keychain, and Galaxy only stores where to find it.

On Windows it is encrypted with DPAPI, the encryption service built into Windows.
Windows derives the key from the user's Windows account and never hands it to
the plugin, so no key has to be stored next to the data it protects. Another
Windows user, or someone who copies Galaxy's database to another computer,
cannot read the login. Programs run by the same Windows user still can.
"""
import base64
import json
import sys
from typing import Dict, Optional

FORMAT_VERSION_DPAPI = "dpapi_v1"
FORMAT_VERSION_KEYCHAIN = "keychain_v1"
KEY_FORMAT_VERSION = "_format_version"
KEY_DATA = "data"

_ENTROPY = b"galaxy-integration-steam"
_CRYPTPROTECT_UI_FORBIDDEN = 0x1
_KEYCHAIN_SERVICE = b"GOG Galaxy Steam plugin"
_KEYCHAIN_ITEM_NOT_FOUND = -25300

PROTECTION = "the macOS Keychain" if sys.platform == "darwin" else "Windows DPAPI"


class CredentialStorageError(Exception):
    pass


def is_supported() -> bool:
    return sys.platform in ("win32", "darwin")


def _dpapi(function_name: str, data: bytes) -> bytes:
    if sys.platform != "win32":
        raise CredentialStorageError("Saving the Steam login is only supported on Windows and macOS")

    import ctypes
    from ctypes import wintypes

    class DataBlob(ctypes.Structure):
        _fields_ = [("cbData", wintypes.DWORD), ("pbData", ctypes.POINTER(ctypes.c_char))]

    def to_blob(value: bytes) -> DataBlob:
        buffer = ctypes.create_string_buffer(value, len(value))
        return DataBlob(len(value), ctypes.cast(buffer, ctypes.POINTER(ctypes.c_char)))

    function = getattr(ctypes.WinDLL("crypt32", use_last_error=True), function_name)
    function.restype = wintypes.BOOL
    function.argtypes = [
        ctypes.POINTER(DataBlob), wintypes.LPVOID, ctypes.POINTER(DataBlob),
        wintypes.LPVOID, wintypes.LPVOID, wintypes.DWORD, ctypes.POINTER(DataBlob),
    ]
    local_free = ctypes.WinDLL("kernel32").LocalFree
    local_free.restype = wintypes.HLOCAL
    local_free.argtypes = [wintypes.HLOCAL]

    source, entropy, result = to_blob(data), to_blob(_ENTROPY), DataBlob()
    if not function(
        ctypes.byref(source), None, ctypes.byref(entropy), None, None,
        _CRYPTPROTECT_UI_FORBIDDEN, ctypes.byref(result),
    ):
        raise CredentialStorageError(f"{function_name} failed with error {ctypes.get_last_error()}")
    try:
        return ctypes.string_at(result.pbData, result.cbData)
    finally:
        local_free(ctypes.cast(result.pbData, ctypes.c_void_p))


def _keychain(account: str, secret: Optional[bytes] = None) -> bytes:
    """Read an account's secret from the Keychain, or save the given one there."""
    import ctypes

    security = ctypes.CDLL("/System/Library/Frameworks/Security.framework/Security")
    core_foundation = ctypes.CDLL("/System/Library/Frameworks/CoreFoundation.framework/CoreFoundation")
    core_foundation.CFRelease.argtypes = [ctypes.c_void_p]
    uint32, text, pointer = ctypes.c_uint32, ctypes.c_char_p, ctypes.c_void_p
    name = (len(_KEYCHAIN_SERVICE), _KEYCHAIN_SERVICE, len(account.encode()), account.encode())
    security.SecKeychainFindGenericPassword.argtypes = [
        pointer, uint32, text, uint32, text, ctypes.POINTER(uint32), ctypes.POINTER(pointer), ctypes.POINTER(pointer)]
    security.SecKeychainAddGenericPassword.argtypes = [
        pointer, uint32, text, uint32, text, uint32, text, ctypes.POINTER(pointer)]
    security.SecKeychainItemModifyAttributesAndData.argtypes = [pointer, pointer, uint32, text]
    security.SecKeychainItemFreeContent.argtypes = [pointer, pointer]

    length, data, item = uint32(), pointer(), pointer()
    status = security.SecKeychainFindGenericPassword(
        None, *name, ctypes.byref(length), ctypes.byref(data), ctypes.byref(item))
    try:
        if status == 0:
            found = ctypes.string_at(data, length.value)
            security.SecKeychainItemFreeContent(None, data)
            if secret is None or secret == found:
                return found
            status = security.SecKeychainItemModifyAttributesAndData(item, None, len(secret), secret)
        elif status == _KEYCHAIN_ITEM_NOT_FOUND and secret is not None:
            status = security.SecKeychainAddGenericPassword(None, *name, len(secret), secret, None)
    finally:
        if item:
            core_foundation.CFRelease(item)
    if status != 0:
        raise CredentialStorageError(f"The Keychain answered with error {status}")
    return secret


def encrypt_credentials(credentials: Dict[str, str]) -> Dict[str, str]:
    secret = json.dumps(credentials).encode("utf-8")
    if sys.platform == "darwin":
        _keychain(credentials["steam_id"], secret)
        return {KEY_FORMAT_VERSION: FORMAT_VERSION_KEYCHAIN, KEY_DATA: credentials["steam_id"]}
    protected = _dpapi("CryptProtectData", secret)
    return {
        KEY_FORMAT_VERSION: FORMAT_VERSION_DPAPI,
        KEY_DATA: base64.b64encode(protected).decode("ascii"),
    }


def decrypt_credentials(stored: Dict[str, str]) -> Dict[str, str]:
    if stored.get(KEY_FORMAT_VERSION) != (FORMAT_VERSION_KEYCHAIN if sys.platform == "darwin" else FORMAT_VERSION_DPAPI):
        raise CredentialStorageError("The login was saved by another plugin version, please sign in again")
    try:
        if sys.platform == "darwin":
            return json.loads(_keychain(stored[KEY_DATA]))
        return json.loads(_dpapi("CryptUnprotectData", base64.b64decode(stored[KEY_DATA])))
    except (KeyError, ValueError) as e:
        raise CredentialStorageError(f"The saved login is damaged: {e!r}") from e
