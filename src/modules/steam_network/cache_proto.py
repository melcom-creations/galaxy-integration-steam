import asyncio
from typing import Any, Dict

from abc import abstractmethod
import logging

logger = logging.getLogger(__name__)


class ProtoCache:
    def __init__(self):
        self._pending_map: Dict = {}
        self._info_map: Dict = {}
        self._ready_event = asyncio.Event()
        self.updated_handler: Any = None

    @abstractmethod
    def _reset(self, args):
        pass

    def reset(self, args):
        self._reset(args)
        self._update_ready_state()  # set if empty

    @abstractmethod
    def _add(self, args):
        pass

    def add(self, args):
        self._add(args)
        self._update_ready_state()

    @abstractmethod
    def _remove(self, args):
        pass

    def remove(self, args):
        self._remove(args)
        self._update_ready_state()

    @abstractmethod
    def update(self, **kwargs):
        pass

    @property
    def ready(self):
        return self._ready_event.is_set()

    async def wait_ready(self, timeout=None):
        try:
            await asyncio.wait_for(self._ready_event.wait(), timeout)
        except asyncio.TimeoutError:
            logger.info("Timed out waiting for games cache to get ready")

    def get(self, key, default=None):
        result = self._info_map.get(key, default)
        return result

    def get_keys(self):
        yield from self._info_map.keys()

    def _update_ready_state(self):
        if not self._pending_map:
            self._ready_event.set()
        else:
            self._ready_event.clear()
