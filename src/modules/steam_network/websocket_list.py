import logging
from typing import AsyncGenerator, Dict
import time
from urllib.parse import urlsplit

from .steam_http_client import SteamHttpClient


logger = logging.getLogger(__name__)

Timeout = float
HostName = str


class WebSocketList:
    def __init__(self, http_client: SteamHttpClient):
        self._http_client = http_client
        self._servers_blacklist: Dict[HostName, Timeout] = {}
    
    @staticmethod 
    def __host_name(url: str) -> HostName:
        host = urlsplit(url).hostname
        if host is None:
            raise ValueError(f"WebSocket URL does not contain a host: {url}")
        return host
    
    def add_server_to_ignored(self, socket_addr: str, timeout_sec: int):
        self._servers_blacklist[self.__host_name(socket_addr)] = time.time() + timeout_sec

    async def get(self, cell_id: int) -> AsyncGenerator[str, None]:
        servers = await self._http_client.get_servers(cell_id)
        logger.debug("Got servers from backend: %s", str(servers))
        sockets = [f"wss://{server}/cmsocket/" for server in servers]
        now = time.time()
        usable = [socket for socket in sockets if now > self._servers_blacklist.get(self.__host_name(socket), 0)]
        if len(usable) < len(sockets):
            logger.info("Avoiding %d of %d servers after recent failures", len(sockets) - len(usable), len(sockets))
        # Steam may offer only a few hosts. A server that failed before is better than none at all.
        for socket in usable or sockets:
            yield socket
