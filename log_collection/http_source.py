"""通过 HTTP/HTTPS 下载离线日志包或日志目录。

五指山里 env_type=ftp 实际常是 HTTP/HTTPS 离线链接，这里统一按 HTTP 处理：
  * URL 是 .tar.gz/.tgz/.tar/.zip/.gz/.bz2 时直接下载并安全解压；
  * URL 是目录时，优先寻找名为 logs 的目录并下载其 home/ 与 var/log/daisy/，
    找不到 logs 目录则递归下载目录中的所有文件；
  * 下载后解压目录中的归档，并从路径中提取节点 token 列表。
"""

from __future__ import annotations

import re
from html.parser import HTMLParser
from pathlib import Path
from urllib.parse import urljoin, urlparse

from .archive import extract_archives_in_tree, safe_extract
from .models import (
    HTTPEnvInfo,
    LogCollectionCase,
    LogCollectionError,
    NodeInfo,
    SourceResult,
    ip_from_token,
)
from .paths import extract_node_tokens

_ARCHIVE_SUFFIXES = (
    ".tar.gz",
    ".tgz",
    ".tar.bz2",
    ".tbz2",
    ".tar",
    ".zip",
    ".gz",
    ".bz2",
)
_MAX_FILES = 20_000


class _LinkParser(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.links: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag.lower() != "a":
            return
        for key, value in attrs:
            if key.lower() == "href" and value:
                self.links.append(value)


def _parse_links(html: str) -> list[str]:
    parser = _LinkParser()
    parser.feed(html)
    return parser.links


class HttpSource:
    def __init__(self, case: LogCollectionCase):
        if case.http_env_info is None:
            raise LogCollectionError("HTTP/FTP case 缺少 ftp_env_info")
        self.case = case
        self.env: HTTPEnvInfo = case.http_env_info

    def collect(self, raw_dir: Path) -> SourceResult:
        result = SourceResult()
        raw_dir.mkdir(parents=True, exist_ok=True)
        try:
            import requests
        except ImportError as exc:  # pragma: no cover - 环境依赖错误
            result.errors.append(
                {
                    "stage": "http",
                    "target": self.env.url,
                    "message": "HTTP 采集需要 requests：pip install requests",
                }
            )
            return result

        session = requests.Session()
        session.verify = self.env.verify_tls
        if self.env.username:
            session.auth = (self.env.username, self.env.password or "")
        try:
            if self._is_archive_url(self.env.url):
                destination = raw_dir / "http" / self._basename_from_url(self.env.url)
                downloaded = self._download_file(session, self.env.url, destination, result)
                if downloaded:
                    try:
                        safe_extract(downloaded, downloaded.parent)
                    except Exception as exc:  # noqa: BLE001
                        result.errors.append(
                            {
                                "stage": "extract",
                                "target": str(downloaded),
                                "message": str(exc),
                            }
                        )
            else:
                log_urls = self._find_log_directories(session, self.env.url, result)
                if log_urls:
                    for log_url in log_urls:
                        self._download_tree(
                            session,
                            log_url,
                            raw_dir / "http",
                            base_url=self.env.url,
                            result=result,
                            depth=0,
                            visited=set(),
                        )
                else:
                    self._download_tree(
                        session,
                        self.env.url,
                        raw_dir / "http",
                        base_url=self.env.url,
                        result=result,
                        depth=0,
                        visited=set(),
                    )
            extract_errors = extract_archives_in_tree(raw_dir)
            for error in extract_errors:
                result.errors.append(
                    {
                        "stage": str(error.get("stage", "extract")),
                        "target": str(error.get("target", "")),
                        "message": str(error.get("message", "")),
                    }
                )
        finally:
            session.close()

        result.nodes = self._nodes_from_tree(raw_dir)
        return result

    def _is_archive_url(self, url: str) -> bool:
        path = urlparse(url).path.lower()
        return any(path.endswith(suffix) for suffix in _ARCHIVE_SUFFIXES)

    def _basename_from_url(self, url: str) -> str:
        path = urlparse(url).path
        name = Path(path).name or "download"
        # URL 中可能有编码字符，去掉路径分隔符即可。
        return re.sub(r"[\\/]+", "_", name)

    def _get(self, session, url: str):
        return session.get(url, timeout=self.env.timeout, stream=True)

    def _download_file(self, session, url: str, destination: Path, result: SourceResult) -> Path | None:
        try:
            with self._get(session, url) as response:
                response.raise_for_status()
                destination.parent.mkdir(parents=True, exist_ok=True)
                with destination.open("wb") as out:
                    for chunk in response.iter_content(chunk_size=1024 * 1024):
                        if chunk:
                            out.write(chunk)
            result.downloaded.append(str(destination))
            return destination
        except Exception as exc:  # noqa: BLE001
            result.errors.append(
                {"stage": "http", "target": url, "message": str(exc)}
            )
            return None

    def _list_links(self, session, url: str, result: SourceResult) -> list[str]:
        try:
            with self._get(session, url) as response:
                response.raise_for_status()
                content = response.text
        except Exception as exc:  # noqa: BLE001
            result.errors.append(
                {"stage": "http", "target": url, "message": str(exc)}
            )
            return []
        links: list[str] = []
        for href in _parse_links(content):
            if href.startswith(("#", "javascript:", "mailto:")):
                continue
            absolute = urljoin(url, href)
            if urlparse(absolute).scheme not in ("http", "https"):
                continue
            if absolute not in links:
                links.append(absolute)
        return links

    def _find_log_directories(self, session, start_url: str, result: SourceResult) -> list[str]:
        """复刻五指山：递归找到一个 logs 目录，再取 home 与 var/log/daisy。"""

        found = self._search_log_dir(
            session,
            start_url,
            result,
            depth=0,
            visited=set(),
        )
        if not found:
            return []
        base = found if found.endswith("/") else found + "/"
        return [base + "home/", base + "var/log/daisy/"]

    def _search_log_dir(
        self,
        session,
        url: str,
        result: SourceResult,
        *,
        depth: int,
        visited: set[str],
    ) -> str | None:
        if depth > 4 or url in visited:
            return None
        visited.add(url)
        parsed = urlparse(url)
        base = url if url.endswith("/") else url + "/"
        path_parts = [part for part in parsed.path.split("/") if part]
        if path_parts and path_parts[-1].lower() == "logs":
            return base
        links = self._list_links(session, url, result)
        child_dirs: list[str] = []
        for link in links:
            link_path = urlparse(link).path
            if not link_path.endswith("/"):
                continue
            parts = [part for part in link_path.split("/") if part]
            if parts and parts[-1].lower() == "logs":
                return link if link.endswith("/") else link + "/"
            child_dirs.append(link)
        for child in child_dirs:
            if urlparse(child).netloc != parsed.netloc:
                continue
            found = self._search_log_dir(
                session,
                child,
                result,
                depth=depth + 1,
                visited=visited,
            )
            if found:
                return found
        return None

    def _relative_local_path(self, url: str, base_url: str) -> Path | None:
        link_path = urlparse(url).path
        base_path = urlparse(base_url).path
        if base_path and not base_path.endswith("/"):
            base_path += "/"
        rel = link_path
        if base_path and link_path.startswith(base_path):
            rel = link_path[len(base_path):]
        rel = rel.lstrip("/")
        parts = [p for p in rel.split("/") if p not in ("", ".", "..")]
        if not parts:
            name = Path(link_path).name
            parts = [name] if name else ["download"]
        return Path(*parts)

    def _download_tree(
        self,
        session,
        url: str,
        dest_root: Path,
        *,
        base_url: str,
        result: SourceResult,
        depth: int,
        visited: set[str],
    ) -> None:
        if depth > self.env.max_depth:
            result.warnings.append(f"HTTP 目录深度超过限制，跳过: {url}")
            return
        if url in visited:
            return
        visited.add(url)
        if len(result.downloaded) >= _MAX_FILES:
            result.warnings.append("HTTP 下载文件数达到上限，后续文件已跳过")
            return
        parsed = urlparse(url)
        if not parsed.path.endswith("/"):
            local = dest_root / self._relative_local_path(url, base_url)
            self._download_file(session, url, local, result)
            return
        links = self._list_links(session, url, result)
        for link in links:
            link_parsed = urlparse(link)
            if link_parsed.netloc != parsed.netloc:
                continue
            if link_parsed.path == parsed.path:
                continue
            if link_parsed.path.endswith("/"):
                self._download_tree(
                    session,
                    link,
                    dest_root,
                    base_url=base_url,
                    result=result,
                    depth=depth + 1,
                    visited=visited,
                )
            else:
                local = dest_root / self._relative_local_path(link, base_url)
                if local in {Path(p) for p in result.downloaded}:
                    continue
                self._download_file(session, link, local, result)
                if len(result.downloaded) >= _MAX_FILES:
                    result.warnings.append("HTTP 下载文件数达到上限，后续文件已跳过")
                    return

    def _nodes_from_tree(self, raw_dir: Path) -> list[NodeInfo]:
        tokens: list[str] = []
        for path in sorted(raw_dir.rglob("*")):
            if not path.is_file():
                continue
            for token in extract_node_tokens(str(path.relative_to(raw_dir))):
                if token not in tokens:
                    tokens.append(token)
        return [
            NodeInfo(ip=ip_from_token(token), token=token)
            for token in sorted(tokens)
        ]
