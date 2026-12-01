"""Typed, bounded capabilities used by super-employee components.

Adapters receive functions for the effects they own. No component depends on
the public service, and callback adapters preserve existing override seams.
Pure transport shapes now live in the conversation domain; this module keeps
the adapter-facing re-exports for existing call sites.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field

from app.application.workspaces import WorkspaceRegistry
from app.domain.app_pure.execution_scope import CapabilityGrant
from app.domain.shared_services.conversation.ports_common import (
    CliResult,
    CliRunner,
    GitCall,
    IdleRunner,
    JsonObject,
    OutboxWriter,
    ParaRequest,
    ResultUpdater,
)
from app.domain.shared_services.conversation.ports_dispatch import MessageSyncPorts, ParaPorts
from app.domain.shared_services.conversation.ports_runtime import (
    CliPorts,
    ConversationPorts,
    DevelopmentPorts,
    WorktreePorts,
)

__all__ = [
    "CliPorts",
    "CliResult",
    "CliRunner",
    "ConversationPorts",
    "DevelopmentPorts",
    "ExecutionContext",
    "GitCall",
    "IdleRunner",
    "JsonObject",
    "MessageSyncPorts",
    "OutboxWriter",
    "ParaPorts",
    "ParaRequest",
    "ResultUpdater",
    "WorkspacePorts",
    "WorktreePorts",
]


@dataclass
class ExecutionContext:
    grant: CapabilityGrant = field(default_factory=CapabilityGrant.product)
    relay_cli_trusted: bool = False


@dataclass(frozen=True)
class WorkspacePorts:
    registry: Callable[[], WorkspaceRegistry]
    verified_relay_root: Callable[[JsonObject], str]
    relay_workspace: Callable[[JsonObject], str]
