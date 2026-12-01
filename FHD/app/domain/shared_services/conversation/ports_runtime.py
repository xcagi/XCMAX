"""Bounded runtime ports for CLI and conversation adapters."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from app.domain.shared_services.conversation.ports_common import (
    CliRunner,
    GitCall,
    IdleRunner,
    JsonObject,
)


@dataclass(frozen=True)
class CliPorts:
    runner: Callable[[], CliRunner]
    apply_scope: Callable[[list[str]], list[str]]
    environment: Callable[[], dict[str, str] | None]
    idle_timeout: Callable[[], float]
    hard_cap: Callable[[], float]
    run_idle: IdleRunner


@dataclass(frozen=True)
class ConversationPorts:
    data_dir: Callable[[], Path]
    workspace: Callable[[JsonObject], str]
    get_session: Callable[[str], JsonObject]
    set_session: Callable[[str, JsonObject], None]
    run_idle: IdleRunner
    idle_timeout: Callable[[], float]
    hard_cap: Callable[[], float]
    apply_scope: Callable[[list[str]], list[str]]


@dataclass(frozen=True)
class WorktreePorts:
    git: GitCall
    is_git_repo: Callable[[str], bool]
    resolve_branch: Callable[[str, str], str]
    persistent_path: Callable[[], str]


@dataclass(frozen=True)
class DevelopmentPorts:
    prepare: Callable[[str, str, str], tuple[str, str] | None]
    verify: Callable[[str], tuple[bool, str]]
    commit: Callable[[str, str, str], tuple[bool, str]]
    remove: Callable[[str, str], None]
    run_once: Callable[[str, str, str], str]
    work_prompt: Callable[[str, str], str]
    fix_prompt: Callable[[str, str], str]
    hard_cap: Callable[[], float]
