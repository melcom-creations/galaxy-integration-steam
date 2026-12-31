"""Run with: python -m unittest discover -t . -s tests

Only the standard library and the bundled modules are needed. The bundled
protobuf falls back to its pure Python version where its Windows binary
cannot load. If another protobuf is installed, add -S to keep it out.
"""
import atexit
import logging
import os
import pathlib
import sys
import tempfile

SRC = pathlib.Path(__file__).resolve().parent.parent / "src"
for path in (SRC, SRC / "modules"):
    sys.path.insert(0, str(path))

# Keep the plugin away from the settings of a real Galaxy installation.
_settings_folder = tempfile.TemporaryDirectory()
atexit.register(_settings_folder.cleanup)
os.environ["LOCALAPPDATA"] = _settings_folder.name

logging.disable(logging.CRITICAL)
