"""Persistent product identity and distinct autonomy facts; never execution grants."""

from datetime import UTC, datetime
from uuid import uuid4

from pydantic import UUID4, AwareDatetime, BaseModel, ConfigDict, Field

LIFE_IDENTITY_OWNER_PREFIX = "identity:account:"
LIFE_IDENTITY_RESERVED_PREFIX = "identity:"
LIFE_IDENTITY_KEY = "life_identity"


class LifeIdentity(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)

    life_id: UUID4 = Field(default_factory=uuid4)
    owner_user_id: int = Field(gt=0)
    tenant_id: int | None = Field(default=None, gt=0)
    identity_version: int = Field(default=1, ge=1)
    created_at: AwareDatetime = Field(default_factory=lambda: datetime.now(UTC))

    def bind(self, owner_user_id: int, tenant_id: int | None) -> "LifeIdentity":
        """A personal owner's enterprise upgrade preserves the original identity."""
        if self.owner_user_id != owner_user_id or self.tenant_id not in (None, tenant_id):
            raise ValueError("life_identity_scope_conflict")
        if self.tenant_id is None and tenant_id is not None:
            return self.model_copy(
                update={"tenant_id": tenant_id, "identity_version": self.identity_version + 1}
            )
        return self


def autonomy_facts(
    *, membership: int | None, enterprise_active: bool, execution_level: int | None
) -> dict:
    """Reflect current facts without treating a preference as independent certification.

    The existing runtime qualification proves a model protocol, not an autonomy
    level. Until S12 supplies independently accepted product evidence, that level
    stays unknown. This projection does not authorize or replace manual task gates.
    """
    entitled = 6 if enterprise_active else 1
    reason = None
    if execution_level is not None:
        reason = (
            "enterprise_license_inactive"
            if execution_level > entitled
            else "independent_certification_missing"
        )
    return {
        "subscription_level": membership,
        "entitled_autonomy_level": entitled,
        "verified_autonomy_level": None,
        "execution_autonomy_level": execution_level,
        "autonomy_activation": "blocked" if execution_level is not None else "not_selected",
        "autonomy_block_reason": reason,
    }
