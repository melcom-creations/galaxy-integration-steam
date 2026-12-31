import asyncio
import json
import logging
import ssl
import urllib.error
import urllib.request
from typing import Any

from galaxy.api.errors import (
    AccessDenied, BackendError, BackendNotAvailable, BackendTimeout, NetworkError,
    TooManyRequests, UnknownBackendResponse, UnknownError,
)


logger = logging.getLogger(__name__)

REQUEST_TIMEOUT_SECONDS = 15
MAX_RESPONSE_BYTES = 8 * 1024 * 1024


class HttpClient:
    """Fetches JSON with the standard library.

    The plugin makes one small request each time it connects (Steam's server
    list), so it doesn't need a full asynchronous HTTP stack.
    """

    def __init__(self, ssl_context: ssl.SSLContext):
        self._opener = urllib.request.build_opener(urllib.request.HTTPSHandler(context=ssl_context))

    async def get_json(self, url: str) -> Any:
        return await asyncio.get_running_loop().run_in_executor(None, self._get_json, url)

    def _get_json(self, url: str) -> Any:
        try:
            with self._opener.open(url, timeout=REQUEST_TIMEOUT_SECONDS) as response:
                body = response.read(MAX_RESPONSE_BYTES)
        except urllib.error.HTTPError as error:
            error.close()
            errors = {401: AccessDenied, 403: AccessDenied, 429: TooManyRequests, 503: BackendNotAvailable}
            raise errors.get(error.code, BackendError if error.code >= 500 else UnknownError)() from error
        except TimeoutError as error:
            raise BackendTimeout() from error
        except urllib.error.URLError as error:
            if isinstance(error.reason, TimeoutError):
                raise BackendTimeout() from error
            raise NetworkError() from error
        except OSError as error:
            raise NetworkError() from error

        try:
            return json.loads(body)
        except ValueError as error:
            logger.warning("Response from %s is not valid JSON", url)
            raise UnknownBackendResponse() from error
