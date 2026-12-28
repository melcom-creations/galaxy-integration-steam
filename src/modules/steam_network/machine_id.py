import hashlib
import logging
import platform
import uuid

logger = logging.getLogger(__name__)


def machine_id() -> bytes:
    """The ID this computer reports to Steam. LocalMachineCache keeps it, so it is created only once."""
    system_id = ""
    if platform.system() == "Windows":
        import winreg
        try:
            # Windows creates this when it is installed. Reading it is immediate.
            with winreg.OpenKey(
                winreg.HKEY_LOCAL_MACHINE, r"SOFTWARE\Microsoft\Cryptography", 0,
                winreg.KEY_READ | winreg.KEY_WOW64_64KEY,
            ) as key:
                system_id = str(winreg.QueryValueEx(key, "MachineGuid")[0])
        except OSError as e:
            logger.warning("Cannot read the Windows machine ID: %r", e)
    return hashlib.sha256(f"{uuid.getnode()}|{system_id}".encode()).digest()
