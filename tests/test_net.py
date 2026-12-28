"""One read of the certificates for every client."""
import asyncio
import re
from pathlib import Path

import httpx

from workforce import net


def test_the_certificates_are_read_once(monkeypatch):
    real, reads = httpx.create_ssl_context, []
    monkeypatch.setattr(httpx, "create_ssl_context", lambda *a, **k: reads.append(1) or real(*a, **k))
    monkeypatch.setattr("httpx._transports.default.create_ssl_context",
                        lambda verify=True, **k: verify if verify is not True else reads.append(1) or real())
    net.certificates.cache_clear()

    async def go():
        for _ in range(5):
            async with net.client(timeout=3) as c:
                assert c.timeout.connect == 3
    asyncio.run(go())
    assert len(reads) == 1
    assert net.certificates().verify_mode.name == "CERT_REQUIRED" and net.certificates().check_hostname


def test_nobody_makes_a_client_of_their_own():
    root = Path(net.__file__).parent
    own = [p.name for p in root.rglob("*.py") if p.name != "net.py" and re.search(r"httpx\.(Async)?Client\(", p.read_text(encoding="utf-8"))]
    assert not own, "use net.client: a client of your own reads the certificates again"
