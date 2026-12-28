"""HTTP clients that share one set of certificates. httpx reads the certificate file again for every client it makes, which
holds up everything Workforce does: about a second each on a busy Windows computer, and Ollama is asked every few seconds."""
from __future__ import annotations

import functools
import ssl

import httpx


@functools.lru_cache(maxsize=1)
def certificates() -> ssl.SSLContext:
    return httpx.create_ssl_context()


def client(**kw) -> httpx.AsyncClient:
    return httpx.AsyncClient(verify=certificates(), **kw)
