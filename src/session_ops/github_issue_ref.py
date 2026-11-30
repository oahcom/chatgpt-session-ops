"""Canonical, immutable references to GitHub Issues.

This module validates GitHub Issue identity without network access. Repository
names are normalized to lowercase so case variants have identical identity
and hashing semantics.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from urllib.parse import urlsplit


class InvalidGitHubIssueRef(ValueError):
    """A GitHub Issue reference is malformed or internally inconsistent."""


_REPOSITORY_PART_RE = re.compile(r"[A-Za-z0-9](?:[A-Za-z0-9.-]*[A-Za-z0-9])?\Z")
_ISSUE_PATH_RE = re.compile(
    r"/([A-Za-z0-9](?:[A-Za-z0-9.-]*[A-Za-z0-9])?)/"
    r"([A-Za-z0-9](?:[A-Za-z0-9.-]*[A-Za-z0-9])?)/issues/([1-9][0-9]*)\Z"
)
_MAX_ISSUE_NUMBER = 2_147_483_647


def _normalize_repository_full_name(value: str) -> str:
    if not isinstance(value, str):
        raise InvalidGitHubIssueRef("repository_full_name must be a string")

    if value.count("/") != 1:
        raise InvalidGitHubIssueRef(
            "repository_full_name must have the form owner/repo"
        )

    owner, repository = value.split("/", 1)
    if (
        not owner
        or not repository
        or _REPOSITORY_PART_RE.fullmatch(owner) is None
        or _REPOSITORY_PART_RE.fullmatch(repository) is None
    ):
        raise InvalidGitHubIssueRef(
            "repository_full_name contains invalid owner/repository characters"
        )

    if owner in {".", ".."} or repository in {".", ".."}:
        raise InvalidGitHubIssueRef("owner and repository cannot be dot segments")

    return owner.lower() + "/" + repository.lower()


def _validate_issue_number(value: int) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise InvalidGitHubIssueRef("issue_number must be an integer")
    if not 1 <= value <= _MAX_ISSUE_NUMBER:
        raise InvalidGitHubIssueRef(
            "issue_number must be between 1 and 2147483647"
        )
    return value


def _normalize_issue_url(
    issue_url: str,
    repository_full_name: str,
    issue_number: int,
) -> str:
    if not isinstance(issue_url, str):
        raise InvalidGitHubIssueRef("issue_url must be a string")

    try:
        parsed = urlsplit(issue_url)
        port = parsed.port
    except ValueError as exc:
        raise InvalidGitHubIssueRef("issue_url is malformed") from exc

    if (
        parsed.scheme.lower() != "https"
        or parsed.hostname is None
        or parsed.hostname.lower() != "github.com"
        or parsed.username is not None
        or parsed.password is not None
        or port is not None
        or parsed.query
        or parsed.fragment
    ):
        raise InvalidGitHubIssueRef(
            "issue_url must be an HTTPS GitHub.com Issue URL"
        )

    match = _ISSUE_PATH_RE.fullmatch(parsed.path)
    if match is None:
        raise InvalidGitHubIssueRef(
            "issue_url must have the form "
            "https://github.com/owner/repo/issues/number"
        )

    url_repository = (
        match.group(1).lower() + "/" + match.group(2).lower()
    )
    try:
        url_number = int(match.group(3))
    except ValueError as exc:
        raise InvalidGitHubIssueRef("issue_url has an invalid Issue number") from exc

    if url_repository != repository_full_name or url_number != issue_number:
        raise InvalidGitHubIssueRef(
            "issue_url does not match repository_full_name and issue_number"
        )

    return (
        "https://github.com/%s/issues/%d"
        % (repository_full_name, issue_number)
    )


@dataclass(frozen=True)
class GitHubIssueRef:
    """Canonical identity for one GitHub Issue."""

    repository_full_name: str
    issue_number: int
    issue_url: str

    def __post_init__(self) -> None:
        normalized = type(self).parse(
            self.repository_full_name,
            self.issue_number,
            self.issue_url,
        )
        object.__setattr__(
            self, "repository_full_name", normalized.repository_full_name
        )
        object.__setattr__(self, "issue_number", normalized.issue_number)
        object.__setattr__(self, "issue_url", normalized.issue_url)

    @classmethod
    def parse(
        cls,
        repository_full_name: str,
        issue_number: int,
        issue_url: str,
    ) -> GitHubIssueRef:
        normalized_repository = _normalize_repository_full_name(
            repository_full_name
        )
        normalized_number = _validate_issue_number(issue_number)
        normalized_url = _normalize_issue_url(
            issue_url,
            normalized_repository,
            normalized_number,
        )
        instance = object.__new__(cls)
        object.__setattr__(
            instance, "repository_full_name", normalized_repository
        )
        object.__setattr__(instance, "issue_number", normalized_number)
        object.__setattr__(instance, "issue_url", normalized_url)
        return instance

    def as_url(self) -> str:
        return self.issue_url


def validate_github_issue_ref(ref: GitHubIssueRef) -> GitHubIssueRef:
    """Validate a reference and return its canonical immutable value."""
    if not isinstance(ref, GitHubIssueRef):
        raise InvalidGitHubIssueRef("ref must be a GitHubIssueRef")

    return GitHubIssueRef.parse(
        ref.repository_full_name,
        ref.issue_number,
        ref.issue_url,
    )
