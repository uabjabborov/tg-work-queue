"""Read-only GitHub.com and self-managed GitLab lookups for canonical review URLs."""

import asyncio
import logging
import os
import re
from dataclasses import dataclass
from ipaddress import IPv4Address, IPv4Network
from urllib.parse import quote, urlsplit

import httpx

from review_urls import ReviewIdentity

logger = logging.getLogger(__name__)
CONCURRENCY = 5
REQUEST_TIMEOUT = 4.0
OWNER_TOKEN_PREFIX = "GITHUB_TOKEN_FOR_"
PRIVATE_NETWORKS = tuple(IPv4Network(cidr) for cidr in ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16"))


@dataclass(frozen=True)
class ReviewMetadata:
    state: str
    title: str | None


def safe_path(path: str) -> bool:
    """Only literal project path components, never escapes, dot segments or query syntax."""
    return all(part not in (".", "..") and re.fullmatch(r"[A-Za-z0-9_.-]+", part)
               for part in path.split("/"))


def gitlab_location(base_url: str, allow_private_http: bool) -> tuple[str, str, str]:
    """Allow HTTP only for an explicitly configured RFC 1918 address, without DNS."""
    try:
        url = urlsplit(base_url)
        prefix = url.path.rstrip("/")
        if (url.hostname and url.port != 0
                and re.fullmatch(r"[a-zA-Z0-9.-]+(?::[0-9]+)?", url.netloc)
                and not re.search(r"[?#\s\x00-\x1f]", base_url)
                and (not prefix or safe_path(prefix[1:]))):
            if url.scheme == "https":
                return url.scheme, url.netloc.lower(), prefix
            if allow_private_http and url.scheme == "http":
                address = IPv4Address(url.hostname)
                if any(address in network for network in PRIVATE_NETWORKS):
                    return url.scheme, url.netloc, prefix
    except ValueError:
        pass
    raise ValueError("Invalid GITLAB_BASE_URL. Use HTTPS or explicitly enable HTTP for a private IPv4 address")


class ReviewAPI:
    def __init__(self, github_token: str = "", gitlab_token: str = "", gitlab_base_url: str = "",
                 transport: httpx.AsyncBaseTransport | None = None, *,
                 github_owner_tokens: dict[str, str] | None = None, allow_private_http: bool = False):
        self.github_token = github_token
        self.github_owner_tokens = github_owner_tokens or {}
        self.gitlab_token = gitlab_token
        self.gitlab_scheme, self.gitlab_host, self.prefix = (
            gitlab_location(gitlab_base_url, allow_private_http) if gitlab_token else ("", "", "")
        )
        self.transport = transport

    @classmethod
    def from_environment(cls, group_id: int | None) -> "ReviewAPI | None":
        github = os.getenv("GITHUB_TOKEN", "").strip()
        # A fine-grained GitHub token belongs to one owner. Environment keys use
        # underscores where the organization's login uses hyphens.
        owners = {
            key.removeprefix(OWNER_TOKEN_PREFIX).lower().replace("_", "-"): value.strip()
            for key, value in os.environ.items()
            if key.startswith(OWNER_TOKEN_PREFIX) and key != OWNER_TOKEN_PREFIX and value.strip()
        }
        gitlab = os.getenv("GITLAB_TOKEN", "").strip()
        if not github and not owners and not gitlab:
            return None
        if group_id is None or group_id >= 0:
            raise ValueError("Review API tokens require TELEGRAM_ALLOWED_GROUP_ID")
        return cls(github, gitlab, os.getenv("GITLAB_BASE_URL", "").strip(), github_owner_tokens=owners,
                   allow_private_http=os.getenv("GITLAB_ALLOW_PRIVATE_HTTP", "").strip().lower() == "true")

    def _github_token_for(self, project: str) -> str:
        owner = project.split("/", 2)[1].lower()
        return self.github_owner_tokens.get(owner, self.github_token)

    def endpoint(self, identity: ReviewIdentity) -> str | None:
        # Never request a user-supplied URL. Only path components reach the configured APIs.
        host, project, number = identity
        if not project.startswith("/") or not re.fullmatch("[0-9]+", number) or not safe_path(project[1:]):
            return None
        if host == "github.com":
            if project.count("/") == 2 and self._github_token_for(project):
                return f"https://api.github.com/repos{project}/pulls/{number}"
            return None
        if self.gitlab_token and host == self.gitlab_host and project.startswith(self.prefix + "/"):
            path = project[len(self.prefix) + 1:]
            if "/" not in path:
                return None  # Require a namespace, never interpret a path as a numeric project ID.
            return (f"{self.gitlab_scheme}://{self.gitlab_host}{self.prefix}/api/v4/projects/"
                    f"{quote(path, safe='')}/merge_requests/{number}")
        return None

    async def _fetch(self, client: httpx.AsyncClient, identity: ReviewIdentity, endpoint: str) -> ReviewMetadata | None:
        github = identity[0] == "github.com"
        headers = ({"Authorization": f"Bearer {self._github_token_for(identity[1])}", "Accept": "application/vnd.github+json"}
                   if github else {"PRIVATE-TOKEN": self.gitlab_token})
        provider = "GitHub" if github else "GitLab"
        try:
            response = await asyncio.wait_for(client.get(endpoint, headers=headers), timeout=REQUEST_TIMEOUT)
            if response.status_code != 200:
                logger.warning("%s review lookup returned HTTP %s", provider, response.status_code)
                return None
            data = response.json()
            if not isinstance(data, dict):
                return None
            number = data.get("number" if github else "iid")
            if number is not None and str(number) != identity[2]:
                return None
            state = data.get("state")
            if github:
                if state not in ("open", "closed"):
                    return None
                if state == "closed" and (data.get("merged") is True or data.get("merged_at")):
                    state = "merged"
            elif state not in ("opened", "locked", "closed", "merged"):
                return None
            title = data.get("title")
            if not isinstance(title, str) or re.search(r"[\x00\ud800-\udfff]", title):
                title = None  # Invalid text cannot go into SQLite or a Telegram message.
            return ReviewMetadata(state, title)
        except (httpx.HTTPError, httpx.InvalidURL, ValueError, OSError, asyncio.TimeoutError, RecursionError) as error:
            # Exception text and response bodies can include credentials or private project data.
            logger.warning("%s review lookup failed (%s)", provider, type(error).__name__)
            return None

    async def fetch_many(self, identities: list[ReviewIdentity], *, timeout: float) -> dict[ReviewIdentity, ReviewMetadata]:
        """Share connections within a batch and keep partial results if the batch times out."""
        endpoints = {key: url for key in identities if (url := self.endpoint(key))}
        if not endpoints:
            return {}
        results = {}
        limit = asyncio.Semaphore(CONCURRENCY)
        async with httpx.AsyncClient(transport=self.transport, follow_redirects=False, trust_env=False,
                                     timeout=REQUEST_TIMEOUT) as client:
            async def fetch(key, url):
                async with limit:
                    metadata = await self._fetch(client, key, url)
                    if metadata:
                        results[key] = metadata

            try:
                await asyncio.wait_for(asyncio.gather(*(fetch(*item) for item in endpoints.items())), timeout)
            except asyncio.TimeoutError:
                logger.warning("Review lookup batch timed out")
        return results
