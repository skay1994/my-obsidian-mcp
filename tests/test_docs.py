import re
from pathlib import Path

import obsidian_vault_mcp

ROOT = Path(__file__).resolve().parents[1]

README_PATH = ROOT / "README.md"
CHANGELOG_PATH = ROOT / "changelog.md"


def read_if_present(path: Path) -> str:
    assert path.exists(), f"missing required documentation file: {path.name}"
    return path.read_text(encoding="utf-8")

CURRENT_TOOLS = {
    "search_vault",
    "read_note",
    "list_files",
    "list_folders",
    "get_metadata",
    "get_backlinks",
    "get_outgoing_links",
    "list_tags",
    "notes_by_tag",
    "recent_notes",
    "regex_search",
    "find_orphans",
    "read_canvas",
    "open_note",
    "write_note",
    "append_note",
    "insert_under_heading",
    "replace_in_note",
    "set_frontmatter",
    "add_tag",
    "remove_tag",
    "append_to_daily_note",
    "create_folder",
    "move_note",
    "copy_note",
    "copy_section",
    "move_section",
    "split_note",
    "delete_note",
}


def test_readme_explains_host_capabilities_setup_and_every_tool():
    readme = read_if_present(README_PATH)
    normalized_readme = " ".join(readme.split())
    required_phrases = (
        "OpenCode is the MCP host.",
        "The model selected in OpenCode decides when to call",
        "does not generate content independently",
        "stdio",
        "2026-07-28",
        "Capabilities",
        "Permissions",
        "Linux and macOS",
        "Windows is not yet supported on main",
        "windows-support",
        "--allow-writes",
        "--allow-dangerous",
        "--disable",
        "python -m pip install '.[test]'",
        '"type": "local"',
        "internal vault folders",
        "Cross-instance appends",
        "no-replace",
    )

    for text in required_phrases:
        assert text in normalized_readme

    tools_section = readme.split("## Tools", maxsplit=1)[1].split(
        "## Development", maxsplit=1
    )[0]
    documented_tools = set(
        re.findall(r"^\|\s*`([a-z_]+)`\s*\|", tools_section, flags=re.MULTILINE)
    )
    implementation_tools = {spec.name for spec in obsidian_vault_mcp._tool_specs()}
    assert documented_tools == implementation_tools
    assert CURRENT_TOOLS == implementation_tools - {"create_file"}


def test_changelog_documents_legacy_and_new_mcp_tool_sets():
    changelog = read_if_present(CHANGELOG_PATH)
    normalized_changelog = " ".join(changelog.split())
    assert "Odysseus" in changelog
    assert "29 tools" in changelog
    assert "OpenCode" in changelog
    assert "30 tools" in changelog
    assert "create_file" in changelog
    assert "windows-support" in changelog
    assert "not imported or modified" in normalized_changelog
    assert "../odysseus-vault-mcp.py" not in changelog
    assert "advisory file locks" in normalized_changelog
    assert "no-replace" in normalized_changelog
    assert "line endings" in normalized_changelog


def test_readme_documents_non_markdown_file_creation_and_direct_links():
    readme = read_if_present(README_PATH)
    assert "Base64" in readme
    assert "Markdown" in readme
    assert "obsidian://open" in readme
