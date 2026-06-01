from __future__ import annotations

import asyncio
import os
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

import aiohttp


class HttpStatusError(RuntimeError):
    def __init__(self, status: int, url: str):
        super().__init__(f"HTTP {status}: {url}")
        self.status = status
        self.url = url


@dataclass
class ProbeResult:
    exists: bool
    size: int = 0
    content_type: str = ""


@dataclass
class SaveResult:
    saved: bool
    skipped: bool
    bytes: int


class FetchClient:
    def __init__(
        self,
        cookies: list[dict[str, Any]] | None = None,
        user_agent: str = "",
        timeout_seconds: int = 30,
    ) -> None:
        self.cookies = cookies or []
        self.user_agent = user_agent
        self.timeout_seconds = timeout_seconds
        self._session: aiohttp.ClientSession | None = None

    async def __aenter__(self) -> "FetchClient":
        timeout = aiohttp.ClientTimeout(total=self.timeout_seconds)
        self._session = aiohttp.ClientSession(timeout=timeout)
        return self

    async def __aexit__(self, *_args: object) -> None:
        if self._session:
            await self._session.close()

    @property
    def session(self) -> aiohttp.ClientSession:
        if not self._session:
            raise RuntimeError("FetchClient must be used as an async context manager")
        return self._session

    def headers_for(self, url: str, extra: dict[str, str] | None = None) -> dict[str, str]:
        headers = {
            "Accept": "*/*",
            "Referer": self._referer_for(url),
        }
        if self.user_agent:
            headers["User-Agent"] = self.user_agent
        cookie_header = self._cookie_header_for(url)
        if cookie_header:
            headers["Cookie"] = cookie_header
        if extra:
            headers.update(extra)
        return headers

    async def fetch_text(self, url: str) -> str:
        async with self.session.get(url, headers=self.headers_for(url)) as response:
            if response.status >= 400:
                raise HttpStatusError(response.status, url)
            return await response.text()

    async def fetch_json(self, url: str) -> Any:
        text = await self.fetch_text(url)
        import json

        return json.loads(text)

    async def probe(self, url: str) -> ProbeResult:
        try:
            async with self.session.head(url, headers=self.headers_for(url), allow_redirects=True) as response:
                if 200 <= response.status < 300:
                    return ProbeResult(True, response_content_length(response), response_content_type(response))
                if response.status not in {405, 501}:
                    return ProbeResult(False, 0, response_content_type(response))
        except Exception:
            pass

        try:
            async with self.session.get(
                url,
                headers=self.headers_for(url, {"Range": "bytes=0-0"}),
                allow_redirects=True,
            ) as response:
                return ProbeResult(
                    response.status in range(200, 300) or response.status == 206,
                    response_content_length(response),
                    response_content_type(response),
                )
        except Exception:
            return ProbeResult(False, 0, "")

    async def save_url_to_path(self, url: str, path: Path, expected_bytes: int = 0) -> SaveResult:
        existing = complete_existing_file(path, expected_bytes)
        if existing is not None:
            return SaveResult(False, True, existing)

        path.parent.mkdir(parents=True, exist_ok=True)
        tmp_path = path.with_name(f"{path.name}.part")
        written = 0
        try:
            async with self.session.get(url, headers=self.headers_for(url), allow_redirects=True) as response:
                if response.status >= 400:
                    raise HttpStatusError(response.status, url)
                with tmp_path.open("wb") as handle:
                    async for chunk in response.content.iter_chunked(1024 * 128):
                        if not chunk:
                            continue
                        handle.write(chunk)
                        written += len(chunk)
            os.replace(tmp_path, path)
            return SaveResult(True, False, written)
        finally:
            if tmp_path.exists():
                tmp_path.unlink(missing_ok=True)

    async def save_text_to_path(self, text: str, path: Path) -> SaveResult:
        data = str(text or "").encode("utf-8")
        existing = complete_existing_file(path, len(data))
        if existing is not None:
            return SaveResult(False, True, existing)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
        return SaveResult(True, False, len(data))

    def _referer_for(self, url: str) -> str:
        parsed = urlparse(url)
        if not parsed.scheme or not parsed.netloc:
            return ""
        return f"{parsed.scheme}://{parsed.netloc}/"

    def _cookie_header_for(self, url: str) -> str:
        parsed = urlparse(url)
        secure = parsed.scheme == "https"
        path = parsed.path or "/"
        pairs: list[str] = []
        for cookie in self.cookies:
            domain = str(cookie.get("domain") or "")
            name = str(cookie.get("name") or "")
            value = str(cookie.get("value") or "")
            cookie_path = str(cookie.get("path") or "/")
            if not name:
                continue
            if cookie.get("secure") and not secure:
                continue
            if not domain_matches(parsed.hostname or "", domain):
                continue
            if not path.startswith(cookie_path.rstrip("/") or "/"):
                continue
            pairs.append(f"{name}={value}")
        return "; ".join(pairs)


def response_content_length(response: aiohttp.ClientResponse) -> int:
    content_range = response.headers.get("Content-Range", "")
    if "/" in content_range:
        try:
            total = int(content_range.rsplit("/", 1)[-1])
            if total > 0:
                return total
        except ValueError:
            pass
    try:
        value = int(response.headers.get("Content-Length", "0"))
    except ValueError:
        value = 0
    return value if value > 0 else 0


def response_content_type(response: aiohttp.ClientResponse) -> str:
    return response.headers.get("Content-Type", "").split(";", 1)[0].strip().lower()


def complete_existing_file(path: Path, expected_bytes: int) -> int | None:
    if expected_bytes <= 0 or not path.exists() or not path.is_file():
        return None
    size = path.stat().st_size
    return size if size == expected_bytes else None


def domain_matches(host: str, domain: str) -> bool:
    clean_domain = domain.lstrip(".").lower()
    clean_host = host.lower()
    return clean_host == clean_domain or clean_host.endswith(f".{clean_domain}")


async def run_limited(items: list[Any], limit: int, worker) -> None:
    semaphore = asyncio.Semaphore(max(1, int(limit or 1)))

    async def run_one(item: Any) -> None:
        async with semaphore:
            await worker(item)

    await asyncio.gather(*(run_one(item) for item in items))

