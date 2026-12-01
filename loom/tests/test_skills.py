"""Skills: frontmatter discovery, L1 injection, malformed-skip, L2 readability.

Discovery + L1 rendering are pure and offline. The "readable via the read tool"
test dispatches the real ``read_file`` builtin against a discovered ``SKILL.md``
— the exact L2 path the model uses.
"""

from __future__ import annotations

from pathlib import Path

from loom.skills import (
    Skill,
    discover_skills,
    inject_skill_metadata,
    load_skill,
    parse_frontmatter,
    project_skill_dirs,
    render_l1,
)
from loom.worker import dispatch_tool

# Path to the shipped demo skills dir.
DEMO_SKILLS = Path(__file__).resolve().parent.parent / "skills"


def _write_skill(root: Path, name: str, frontmatter: str, body: str = "body text") -> Path:
    d = root / name
    d.mkdir(parents=True)
    md = d / "SKILL.md"
    md.write_text(f"---\n{frontmatter}\n---\n\n{body}\n", encoding="utf-8")
    return md


# --- frontmatter parsing --------------------------------------------------- #


def test_parse_flat_frontmatter() -> None:
    fields, body = parse_frontmatter('---\nname: demo\ndescription: "does a thing"\n---\nhello\n')
    assert fields == {"name": "demo", "description": "does a thing"}
    assert body.strip() == "hello"


def test_parse_folded_block_scalar() -> None:
    text = "---\nname: demo\ndescription: >\n  line one\n  line two\n---\nbody\n"
    fields, _ = parse_frontmatter(text)
    assert fields["description"] == "line one line two"


def test_no_frontmatter_returns_empty() -> None:
    fields, body = parse_frontmatter("no fence here\njust text")
    assert fields == {}
    assert body == "no fence here\njust text"


def test_unterminated_frontmatter_is_malformed() -> None:
    fields, _ = parse_frontmatter("---\nname: x\ndescription: y\n")  # no closing fence
    assert fields == {}


# --- discovery ------------------------------------------------------------- #


def test_discover_parses_valid_skills(tmp_path: Path) -> None:
    _write_skill(tmp_path, "alpha", "name: alpha\ndescription: does alpha")
    _write_skill(tmp_path, "beta", "name: beta\ndescription: does beta")
    skills = discover_skills([tmp_path])
    assert [s.name for s in skills] == ["alpha", "beta"]
    assert skills[0].description == "does alpha"


def test_malformed_skill_is_skipped_not_crashed(tmp_path: Path) -> None:
    _write_skill(tmp_path, "good", "name: good\ndescription: fine")
    _write_skill(tmp_path, "nofm", "not: frontmatter")  # missing name+description
    (tmp_path / "empty").mkdir()
    (tmp_path / "empty" / "SKILL.md").write_text("", encoding="utf-8")
    skills = discover_skills([tmp_path])
    assert [s.name for s in skills] == ["good"]  # bad ones dropped, no exception


def test_later_dir_shadows_earlier_same_name(tmp_path: Path) -> None:
    a = tmp_path / "a"
    b = tmp_path / "b"
    _write_skill(a, "dup", "name: dup\ndescription: from a")
    _write_skill(b, "dup", "name: dup\ndescription: from b")
    skills = discover_skills([a, b])
    assert len(skills) == 1
    assert skills[0].description == "from b"


def test_missing_dir_ignored() -> None:
    assert discover_skills([Path("/nonexistent/loom/skills")]) == []


def test_description_truncated_to_cap(tmp_path: Path) -> None:
    long = "x" * 2000
    _write_skill(tmp_path, "big", f"name: big\ndescription: {long}")
    skill = discover_skills([tmp_path])[0]
    assert len(skill.description) <= 1024


def test_version_parsed_from_frontmatter(tmp_path: Path) -> None:
    _write_skill(tmp_path, "vee", "name: vee\ndescription: has a version\nversion: 2")
    skill = discover_skills([tmp_path])[0]
    assert skill.version == "2"


def test_version_defaults_when_absent(tmp_path: Path) -> None:
    _write_skill(tmp_path, "plain", "name: plain\ndescription: no version field")
    skill = discover_skills([tmp_path])[0]
    assert skill.version == "1"


# --- L1 rendering + injection ---------------------------------------------- #


def test_render_l1_lists_name_and_description() -> None:
    skills = [
        Skill(
            name="alpha",
            description="does alpha",
            path=Path("/s/a/SKILL.md"),
            directory=Path("/s/a"),
        ),
    ]
    block = render_l1(skills)
    assert "alpha — does alpha" in block
    assert "/s/a/SKILL.md" in block  # tells the model how to open L2


def test_render_l1_empty_when_no_skills() -> None:
    assert render_l1([]) == ""


def test_inject_appends_block_to_prompt() -> None:
    skills = [Skill("alpha", "does alpha", Path("/s/a/SKILL.md"), Path("/s/a"))]
    out = inject_skill_metadata("SYSTEM PROMPT", skills)
    assert out.startswith("SYSTEM PROMPT")
    assert "Available skills" in out
    assert "alpha — does alpha" in out


def test_inject_noop_when_no_skills() -> None:
    assert inject_skill_metadata("SYSTEM", []) == "SYSTEM"


def test_project_skill_dirs_order(tmp_path: Path) -> None:
    extra = tmp_path / "shared"
    dirs = project_skill_dirs(tmp_path, extra=[extra])
    assert dirs == [tmp_path / "skills", extra]


# --- L2 readable via the read tool + the shipped demo skills --------------- #


def test_demo_skills_discovered() -> None:
    skills = discover_skills([DEMO_SKILLS])
    names = {s.name for s in skills}
    assert {"repo-snapshot", "safe-cleanup"} <= names


def test_skill_md_readable_via_read_tool() -> None:
    skill = load_skill(DEMO_SKILLS / "repo-snapshot" / "SKILL.md")
    assert skill is not None
    # The model opens L2 with the ordinary read_file builtin — no special dispatch.
    content = dispatch_tool("read_file", {"path": str(skill.path)}, allowed=("read_file",))
    assert "repo-snapshot" in content
    assert "snapshot.py" in content  # points at its L3 resource
