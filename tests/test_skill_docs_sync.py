"""The two SKILL.md copies must stay byte-identical.

``skills/cli-anything-nightscout/SKILL.md`` is the repo-root agent skill and
``cli_anything/nightscout/skills/SKILL.md`` is the packaged copy shipped in
the wheel (see ``setup.py`` package_data). They are the same document in two
places — if they drift, agents get different guidance depending on how the
harness was installed. This test fails the moment either copy is edited
without the other.
"""

from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]

# Repo-root (agent-discovery) copy vs packaged copy.
ROOT_SKILL = REPO_ROOT / "skills" / "cli-anything-nightscout" / "SKILL.md"
PACKAGED_SKILL = REPO_ROOT / "cli_anything" / "nightscout" / "skills" / "SKILL.md"


class TestSkillDocsSync:
    def test_both_skill_files_exist(self):
        assert ROOT_SKILL.is_file(), f"missing repo-root skill doc: {ROOT_SKILL}"
        assert PACKAGED_SKILL.is_file(), f"missing packaged skill doc: {PACKAGED_SKILL}"

    def test_skill_files_are_byte_identical(self):
        root_bytes = ROOT_SKILL.read_bytes()
        packaged_bytes = PACKAGED_SKILL.read_bytes()
        assert root_bytes == packaged_bytes, (
            "skills/cli-anything-nightscout/SKILL.md and "
            "cli_anything/nightscout/skills/SKILL.md differ — copy the "
            "correct one over the other (check the code first; the "
            "packaged copy carries the profile-export / report-compare rows)"
        )
