"""The setuid-helper check must ask each helper for the capability it needs.

C4: ``newuidmap`` writes the UID map and needs ``cap_setuid``; ``newgidmap``
writes the GID map and needs ``cap_setgid``. The probe required ``cap_setuid``
from both, so on any distribution that ships ``newgidmap`` with ``cap_setgid``
and nothing else — which is the correct packaging — the check failed. The service
then refused to boot precisely where rootless Podman *was* properly configured.

That was found by running into it on a host, and after the fix nothing in the
repository called ``probe_sandbox`` or ``require_sandbox`` at all, so the revert
was free. These tests exercise the real probe with only the host lookups stubbed:
``shutil.which`` for the binaries and ``_run`` for the ``getcap`` output. The
capability decision itself is the production one.
"""

from __future__ import annotations

import pytest

from punty.system.sandbox_probe import (
    SandboxUnavailable,
    probe_sandbox,
    require_sandbox,
)

#: Paths that do not exist, so the ``setuid-root`` fallback cannot mask the
#: capability decision under test.
HELPERS = {
    "newuidmap": "/nonexistent/bin/newuidmap",
    "newgidmap": "/nonexistent/bin/newgidmap",
}


def _stub_host(
    monkeypatch: pytest.MonkeyPatch,
    capabilities: dict[str, str],
    *,
    present: frozenset[str] = frozenset(HELPERS),
) -> None:
    """Answer only the lookups the helper check makes; fail everything else."""

    from punty.system import sandbox_probe

    def which(name: str) -> str | None:
        if name == "podman":
            return "/usr/bin/podman"
        if name in HELPERS and name in present:
            return HELPERS[name]
        return None

    def run(argv: list[str], timeout: float = 0.0) -> tuple[int, str, str]:
        if argv[:2] == ["podman", "--version"]:
            return 0, "podman version 5.0.0", ""
        if argv[0] == "getcap":
            for helper, path in HELPERS.items():
                if argv[1] == path:
                    granted = capabilities.get(helper)
                    return (0, f"{path} {granted}=ep", "") if granted else (0, "", "")
            return 1, "", "unknown path"
        # Every other probe step is outside this test and must not reach the host.
        return 1, "", "not stubbed"

    monkeypatch.setattr(sandbox_probe.shutil, "which", which)
    monkeypatch.setattr(sandbox_probe, "_run", run)


def _helper_check(probe):
    return next(check for check in probe.checks if check.name == "newuidmap_capable")


def test_each_helper_is_asked_for_the_capability_it_actually_needs(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The correctly packaged host: cap_setuid on one, cap_setgid on the other."""

    _stub_host(monkeypatch, {"newuidmap": "cap_setuid", "newgidmap": "cap_setgid"})
    check = _helper_check(probe_sandbox("example.invalid/image@sha256:" + "0" * 64))
    assert check.passed, (
        "a host with newuidmap=cap_setuid and newgidmap=cap_setgid is correctly "
        f"configured for rootless Podman, and the probe rejected it: {check.evidence}"
    )


@pytest.mark.parametrize(
    ("capabilities", "expected"),
    [
        ({"newuidmap": "cap_setgid", "newgidmap": "cap_setgid"}, "newuidmap"),
        ({"newuidmap": "cap_setuid", "newgidmap": "cap_setuid"}, "newgidmap"),
        ({"newuidmap": "cap_setuid"}, "newgidmap"),
        ({"newgidmap": "cap_setgid"}, "newuidmap"),
    ],
)
def test_a_helper_without_its_own_capability_fails_the_check(
    capabilities: dict[str, str], expected: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The check must still be a check: the right capability on the wrong helper fails.

    Without these, "ask each helper for its own capability" could be satisfied by
    asking for nothing at all.
    """

    _stub_host(monkeypatch, capabilities)
    check = _helper_check(probe_sandbox("example.invalid/image@sha256:" + "0" * 64))
    assert not check.passed
    assert expected in check.evidence


def test_a_missing_helper_binary_fails_the_check(monkeypatch: pytest.MonkeyPatch) -> None:
    _stub_host(
        monkeypatch,
        {"newuidmap": "cap_setuid", "newgidmap": "cap_setgid"},
        present=frozenset({"newuidmap"}),
    )
    check = _helper_check(probe_sandbox("example.invalid/image@sha256:" + "0" * 64))
    assert not check.passed
    assert "newgidmap: missing" in check.evidence


def test_require_sandbox_reports_the_helper_failure_rather_than_hiding_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The startup entry point refuses, and names what was wrong.

    ``require_sandbox`` is what the service calls when the sandboxed executor is
    requested, so its failure text is the operator's only diagnosis.
    """

    _stub_host(monkeypatch, {"newuidmap": "cap_setuid", "newgidmap": "cap_setuid"})
    with pytest.raises(SandboxUnavailable) as failure:
        require_sandbox("example.invalid/image@sha256:" + "0" * 64)

    failures = {check.name for check in failure.value.probe.failures}
    assert "newuidmap_capable" in failures
    assert "cap_setgid" in _helper_check(failure.value.probe).evidence
