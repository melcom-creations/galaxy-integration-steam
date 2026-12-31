"""Options the user can change in a text file, because Galaxy has no settings page for plugins.

The file lives outside the plugin's folder, so that updating the plugin keeps it.
"""
import configparser
import logging
import os
import pathlib
import re
import sys
from typing import NamedTuple, Optional

logger = logging.getLogger(__name__)

SECTION = "steam"
TEMPLATE = """\
; Settings of the Steam plugin for GOG Galaxy.
; Save this file and restart Galaxy after changing it.

[steam]

; Also import demos and playtests: yes or no
import_demos = no

; Show Windows notifications, for example when the connection to Steam is lost: yes or no
notifications = yes
"""


class Settings(NamedTuple):
    import_demos: bool = False
    notifications: bool = True


def settings_path() -> Optional[pathlib.Path]:
    local_app_data = os.environ.get("LOCALAPPDATA")
    if not local_app_data and sys.platform == "darwin":
        local_app_data = os.path.expanduser("~/Library/Application Support")
    if not local_app_data:
        return None
    return pathlib.Path(local_app_data, "GOG.com", "Galaxy", "Configuration", "plugins", "steam", "settings.ini")


def save_import_demos(settings: Settings) -> bool:
    """Write this one setting, leaving the rest of the file as the user has it. False means it didn't work."""
    path = settings_path()
    if path is None:
        return False
    line = f"import_demos = {'yes' if settings.import_demos else 'no'}"
    temporary = path.with_suffix(".tmp")
    try:
        text = _replace_line(path, line, settings)
        path.parent.mkdir(parents=True, exist_ok=True)
        temporary.write_text(text, encoding="utf-8")
        temporary.replace(path)
    except OSError as error:
        logger.warning("Cannot save the settings: %s", type(error).__name__)
        return False
    logger.info("Saved settings: %s", settings)
    return True


def _replace_line(path: pathlib.Path, line: str, settings: Settings) -> str:
    pattern = re.compile(r"^[ \t]*import_demos[ \t]*[=:].*$", re.MULTILINE | re.IGNORECASE)
    try:
        text, count = pattern.subn(line, path.read_text(encoding="utf-8-sig"))
        parser = configparser.ConfigParser(interpolation=None)
        parser.read_string(text)
        if count == 1 and parser.has_option(SECTION, "import_demos"):
            return text
    except (FileNotFoundError, UnicodeError, configparser.Error):
        pass
    # missing or damaged, so start again
    template = TEMPLATE if settings.notifications else TEMPLATE.replace("notifications = yes", "notifications = no")
    return pattern.sub(line, template)


def load_settings() -> Settings:
    """Read the settings, and create the file with the defaults if it doesn't exist yet."""
    path = settings_path()
    if path is None:
        return Settings()
    try:
        if not path.exists():
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(TEMPLATE, encoding="utf-8")
        parser = configparser.ConfigParser(interpolation=None)
        parser.read_string(path.read_text(encoding="utf-8-sig"))
        settings = Settings(
            import_demos=parser.getboolean(SECTION, "import_demos", fallback=False),
            notifications=parser.getboolean(SECTION, "notifications", fallback=True),
        )
    except (OSError, ValueError, configparser.Error) as error:
        logger.warning("Cannot use the settings file, using the defaults: %s", type(error).__name__)
        return Settings()
    logger.info("Settings: %s", settings)
    return settings
