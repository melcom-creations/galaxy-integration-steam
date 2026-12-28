import platform
import os
import time
import uuid
import logging
import secrets
import hashlib
import subprocess

logger = logging.getLogger(__name__)

# Cache for system ID to avoid repeated system calls
_system_id_cache = None

# Retry tuning for __system_id_impl(). Right after a Windows boot, the WMI
# service (Winmgmt) can still be starting up, which makes the "wmic" call
# below fail for the first few seconds. Retrying briefly gives WMI a chance
# to become available instead of silently falling back to an empty system
# id for that process lifetime. Kept deliberately small: this call runs
# synchronously from an async context, so each retry (plus the underlying
# subprocess's own timeout) blocks the plugin's event loop.
_SYSTEM_ID_RETRY_ATTEMPTS = 3
_SYSTEM_ID_RETRY_DELAY_SECONDS = 1.0

def machine_id_v2() -> bytes:
    try:
        return hashlib.sha256(f"{'|'.join(platform.uname())}|{os.getlogin()}|{__safe_get_node()}|{__system_id()}".encode()).digest()
    except Exception as e:
        logger.warning(f"Failed to generate machine ID: {e}")
        return secrets.token_bytes(hashlib.sha256().digest_size)

def machine_id_v3() -> bytes:
    """Generate machine ID v3 (Python version independent)"""
    # Exclude platform.uname() to avoid Python version dependencies
    return hashlib.sha256(f"{os.getlogin()}|{__safe_get_node()}|{__system_id()}".encode()).digest()

# Backward compatibility alias for protocol_client.py
machine_id = machine_id_v3

def __safe_get_node() -> str:
    try:
        node = uuid.getnode()
        if node != uuid.getnode():
            logger.warning("getnode is not deterministic, using fallback")
            return "fallback"
        return str(node)
    except Exception as e:
        logger.warning(f"Failed to get node: {e}")
        return "fallback"

def __system_id_windows_powershell_fallback() -> bytes:
    """Look up the hardware UUID via PowerShell.

    Used when wmic.exe isn't available at all (Microsoft has been removing
    it from current Windows builds). PowerShell ships with every supported
    version of Windows, so this covers machines where wmic is simply gone
    rather than just slow to start.
    """
    try:
        result = subprocess.run(
            ["powershell", "-NoProfile", "-Command",
             "(Get-CimInstance -ClassName Win32_ComputerSystemProduct).UUID"],
            capture_output=True,
            text=True,
            timeout=10
        )

        if result.returncode != 0:
            logger.warning(f"PowerShell UUID fallback failed with return code {result.returncode}: {result.stderr}")
            return b""

        uuid_value = result.stdout.strip()
        if not uuid_value:
            logger.warning("PowerShell UUID fallback returned empty output")
            return b""

        return f"UUID={uuid_value}".encode('utf-8')

    except subprocess.TimeoutExpired:
        logger.warning("PowerShell UUID fallback timed out")
        return b""
    except FileNotFoundError:
        logger.warning("PowerShell not found either, giving up on system ID")
        return b""
    except Exception as e:
        logger.warning(f"PowerShell UUID fallback failed: {e}")
        return b""

def __system_id_impl() -> bytes:
    """Internal implementation to get system ID by calling platform-specific commands."""
    try:
        system = platform.system()

        if system == "Windows":
            # Execute the wmic command to get the UUID on Windows
            try:
                result = subprocess.run(
                    ["wmic", "csproduct", "get", "UUID", "/format:list"],
                    capture_output=True,
                    text=True,
                    timeout=10
                )
            except FileNotFoundError:
                # wmic.exe has been removed from some current Windows builds
                # (Microsoft has been phasing it out). Fall back to the
                # PowerShell equivalent, which is present on all supported
                # Windows versions.
                logger.warning("wmic not found, falling back to PowerShell")
                return __system_id_windows_powershell_fallback()

            if result.returncode != 0:
                logger.warning(f"wmic command failed with return code {result.returncode}: {result.stderr}")
                return __system_id_windows_powershell_fallback()

            # Filter output to get only the line starting with "UUID"
            for line in result.stdout.splitlines():
                if line.strip().startswith("UUID"):
                    return line.encode('utf-8')

            logger.warning("UUID not found in wmic output")
            return __system_id_windows_powershell_fallback()

        elif system == "Darwin":  # macOS
            # Execute system_profiler command to get the hardware UUID on macOS
            result = subprocess.run(
                ["system_profiler", "SPHardwareDataType"],
                capture_output=True,
                text=True,
                timeout=10
            )

            if result.returncode != 0:
                logger.warning(f"system_profiler command failed with return code {result.returncode}: {result.stderr}")
                return b""

            # Filter output to get only the line starting with "Hardware UUID"
            for line in result.stdout.splitlines():
                if line.strip().startswith("Hardware UUID"):
                    return line.encode('utf-8')

            logger.warning("Hardware UUID not found in system_profiler output")
            return b""

        else:
            logger.warning(f"__system_id is not supported on {system}")
            return b""

    except subprocess.TimeoutExpired:
        logger.warning("System ID command timed out")
        return b""
    except FileNotFoundError:
        logger.warning("System ID command not found")
        return b""
    except Exception as e:
        logger.warning(f"Failed to get system ID: {e}")
        return b""

def __system_id_with_retry() -> bytes:
    """Retry the system ID lookup a few times before giving up.

    Right after a Windows boot, "wmic" can fail or time out for a few
    seconds while the WMI service is still starting. A single failed
    attempt here used to silently produce an empty system id, which made
    the derived credential-encryption key differ from the one used when
    credentials were last saved - causing decryption to fail and forcing
    a full re-login once per boot. Retrying with a short delay lets WMI
    finish starting up instead of treating a transient startup hiccup as
    if the machine has no system id at all.
    """
    result = b""
    for attempt in range(1, _SYSTEM_ID_RETRY_ATTEMPTS + 1):
        result = __system_id_impl()

        if result:
            if attempt > 1:
                logger.info(f"System ID lookup succeeded on attempt {attempt}/{_SYSTEM_ID_RETRY_ATTEMPTS}")
            return result

        if attempt < _SYSTEM_ID_RETRY_ATTEMPTS:
            logger.warning(
                f"System ID lookup returned empty on attempt {attempt}/{_SYSTEM_ID_RETRY_ATTEMPTS}, "
                f"retrying in {_SYSTEM_ID_RETRY_DELAY_SECONDS}s"
            )
            time.sleep(_SYSTEM_ID_RETRY_DELAY_SECONDS)

    logger.warning(f"System ID lookup still empty after {_SYSTEM_ID_RETRY_ATTEMPTS} attempts, giving up")
    return result

def __system_id() -> bytes:
    """Get system ID by calling platform-specific commands to get hardware UUID."""
    global _system_id_cache

    if _system_id_cache is None:
        _system_id_cache = __system_id_with_retry()

    return _system_id_cache
