"""Reads the few fields the plugin needs from Steam's app metadata.

Steam describes each app with kilobytes of text (artwork, languages, depots).
Building a full dictionary for every app is slow in large libraries, so this
walks the text once and keeps only the top level of "common" and "extended".
"""
import re
from typing import Dict, NamedTuple, Optional

import vdf

_TOKEN = re.compile(r'"((?:[^"\\]|\\.)*)"|([{}])', re.DOTALL)
_SECTIONS = ("common", "extended")


class AppInfo(NamedTuple):
    title: str
    type: str
    parent: Optional[str]


def _scan(text: str) -> Optional[Dict[str, Dict[str, str]]]:
    """Return the wanted sections, or None when the text isn't laid out as expected."""
    result: Dict[str, Dict[str, str]] = {}
    depth = 0
    section = None  # name of the open depth-2 section, when it is one we want
    key = None

    for match in _TOKEN.finditer(text):
        bracket = match.group(2)
        if bracket is None:
            if key is None:
                key = match.group(1)
            else:
                if depth == 2 and section is not None:
                    value = match.group(1)
                    result[section][key.lower()] = vdf._unescape(value) if "\\" in value else value
                key = None
        elif bracket == "{":
            if key is None:
                return None
            depth += 1
            if depth == 2:
                section = key.lower() if key.lower() in _SECTIONS else None
                if section is not None:
                    result.setdefault(section, {})
            key = None
        else:
            if key is not None or depth == 0:
                return None
            depth -= 1
            if depth == 1:
                section = None
                if len(result) == len(_SECTIONS):
                    return result
            elif depth == 0:
                return result
    return None


def _parse_fully(text: str) -> Dict[str, Dict[str, str]]:
    appinfo = vdf.loads(text)["appinfo"]
    return {
        name: {k.lower(): v for k, v in appinfo.get(name, {}).items() if isinstance(v, str)}
        for name in _SECTIONS
    }


def parse_app_info(text: str) -> Optional[AppInfo]:
    """Return an app's title, type and parent, or None if Steam left out its name or type."""
    sections = _scan(text)
    if sections is None:
        sections = _parse_fully(text)

    common = sections.get("common", {})
    title, type_ = common.get("name"), common.get("type")
    if not title or not type_:
        return None
    type_ = type_.lower()
    parent = None
    if type_ == "dlc":
        parent = sections.get("extended", {}).get("dlcforappid") or common.get("parent")
    return AppInfo(title, type_, parent)
