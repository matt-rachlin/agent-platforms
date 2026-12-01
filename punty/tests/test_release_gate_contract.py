from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def test_portable_release_gate_covers_the_full_frontend_platform() -> None:
    gate = (ROOT / "scripts" / "release-gate.sh").read_text(encoding="utf-8")

    assert "npm test" in gate
    assert "npm run check" in gate
    assert "npm run build" in gate
    assert "npm run test:visual" in gate
    assert "SOURCE_DATE_EPOCH=${SOURCE_DATE_EPOCH:-1786413600}" in gate
    assert "npm --prefix apps/web" not in gate


def test_make_targets_use_the_workspace_level_frontend_gate() -> None:
    makefile = (ROOT / "Makefile").read_text(encoding="utf-8")
    test_target = makefile.split("test-web:\n", 1)[1].split("\ncontracts:", 1)[0]
    # Split on "\ncheck:" rather than the full "check: contracts secrets ..." line:
    # the check target's prerequisite list grows as more gates are added (lint,
    # format-check, typecheck, offload-boundary-check, ...), and hardcoding the
    # exact prerequisite text here made this test break on that unrelated growth
    # rather than on anything about the frontend gate it actually checks.
    check_target = makefile.split("\ncheck:", 1)[1].split("\nrelease-gate:", 1)[0]

    assert "if [ -d node_modules ]; then npm test" in test_target
    assert "npm run check && npm run build" in check_target
    assert "npm --prefix apps/web" not in test_target + check_target
