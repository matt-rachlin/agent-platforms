from __future__ import annotations

from punty.policy.engine import attenuate_grants
from punty.policy.models import GrantSet, SideEffectLevel
from punty.skills.models import SkillAuthorization, SkillManifest


def authorize_skill(
    manifest: SkillManifest,
    *,
    invoker_grants: GrantSet,
    workspace_grants: GrantSet,
    approval_grants: GrantSet | None = None,
) -> SkillAuthorization:
    """Compute invocation grants without allowing a Skill or approval to add authority."""

    skill_ceiling = manifest.capability_policy.as_grants()
    base = attenuate_grants(invoker_grants, skill_ceiling, workspace_grants)
    missing = sorted(set(manifest.capability_policy.required) - base.tools)
    if missing:
        return SkillAuthorization(
            allowed=False,
            reason="invoker/workspace authority does not contain every required skill capability",
            effective_grants=base,
            missing_capabilities=missing,
        )

    approval_required = (
        manifest.capability_policy.approval_class != "none"
        or SideEffectLevel.parse(skill_ceiling.max_side_effect) >= SideEffectLevel.EXTERNAL_WRITE
    )
    if approval_required and approval_grants is None:
        return SkillAuthorization(
            allowed=False,
            requires_approval=True,
            reason=(
                "skill invocation requires approval class "
                f"{manifest.capability_policy.approval_class!r}"
            ),
            effective_grants=base,
        )
    effective = base if approval_grants is None else attenuate_grants(base, approval_grants)
    missing_after_approval = sorted(set(manifest.capability_policy.required) - effective.tools)
    if missing_after_approval:
        return SkillAuthorization(
            allowed=False,
            reason="approval attenuation removed a required skill capability",
            effective_grants=effective,
            missing_capabilities=missing_after_approval,
        )
    return SkillAuthorization(
        allowed=True,
        reason="effective grants are the intersection of invoker, skill, workspace, and approval ceilings",
        effective_grants=effective,
    )


__all__ = ["authorize_skill"]
