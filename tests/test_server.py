import asyncio
import base64
import os
import subprocess
import sys
import threading
import time
from datetime import date
from pathlib import Path
from urllib.parse import quote

import pytest
from mcp import Client, StdioServerParameters

import obsidian_vault_mcp
from obsidian_vault_mcp import create_server

pytestmark = pytest.mark.skipif(
    os.name == "nt",
    reason="The main branch supports Linux/macOS; Windows is developed on windows-support.",
)


OLD_TOOLS = {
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

LEGACY_TOOL_INPUTS = {
    "search_vault": ({"query": "string", "limit": "integer"}, ["query"]),
    "read_note": ({"path": "string", "offset": "integer"}, ["path"]),
    "list_files": ({"folder": "string"}, []),
    "list_folders": ({}, []),
    "get_metadata": ({"path": "string"}, ["path"]),
    "get_backlinks": ({"path": "string"}, ["path"]),
    "get_outgoing_links": ({"path": "string"}, ["path"]),
    "list_tags": ({}, []),
    "notes_by_tag": ({"tag": "string"}, ["tag"]),
    "recent_notes": ({"days": "integer", "limit": "integer"}, []),
    "regex_search": (
        {"pattern": "string", "flags": "string", "limit": "integer"},
        ["pattern"],
    ),
    "find_orphans": ({}, []),
    "read_canvas": ({"path": "string"}, ["path"]),
    "open_note": ({"path": "string"}, ["path"]),
    "write_note": ({"path": "string", "content": "string"}, ["path", "content"]),
    "append_note": ({"path": "string", "text": "string"}, ["path", "text"]),
    "insert_under_heading": (
        {"path": "string", "heading": "string", "text": "string"},
        ["path", "heading", "text"],
    ),
    "replace_in_note": (
        {"path": "string", "find": "string", "replace": "string"},
        ["path", "find", "replace"],
    ),
    "set_frontmatter": (
        {"path": "string", "key": "string", "value": "any"},
        ["path", "key", "value"],
    ),
    "add_tag": ({"path": "string", "tag": "string"}, ["path", "tag"]),
    "remove_tag": ({"path": "string", "tag": "string"}, ["path", "tag"]),
    "append_to_daily_note": ({"text": "string"}, ["text"]),
    "create_folder": ({"path": "string"}, ["path"]),
    "move_note": ({"from": "string", "to": "string"}, ["from", "to"]),
    "copy_note": (
        {"from": "string", "to": "string", "overwrite": "boolean"},
        ["from", "to"],
    ),
    "copy_section": (
        {
            "from": "string",
            "heading": "string",
            "to": "string",
            "under_heading": "string",
        },
        ["from", "heading", "to"],
    ),
    "move_section": (
        {
            "from": "string",
            "heading": "string",
            "to": "string",
            "under_heading": "string",
        },
        ["from", "heading", "to"],
    ),
    "split_note": (
        {"path": "string", "dest_folder": "string", "level": "integer"},
        ["path"],
    ),
    "delete_note": ({"path": "string"}, ["path"]),
}

CREATE_FILE_INPUT_SCHEMA = {
    "type": "object",
    "properties": {
        "path": {
            "type": "string",
            "description": "Vault-relative file path; .md and .markdown are refused.",
        },
        "content": {
            "type": "string",
            "description": "UTF-8 text or Base64-encoded bytes.",
        },
        "encoding": {"type": "string", "enum": ["utf-8", "base64"]},
    },
    "required": ["path", "content", "encoding"],
    "additionalProperties": False,
}

CREATE_FILE_OUTPUT_SCHEMA = {
    "type": "object",
    "properties": {
        "path": {"type": "string"},
        "size_bytes": {"type": "integer"},
        "uri": {"type": "string"},
    },
    "required": ["path", "size_bytes", "uri"],
    "additionalProperties": False,
}


def expected_input_schema(properties, required):
    schema_types = {
        "string": {"type": "string"},
        "integer": {"type": "integer"},
        "boolean": {"type": "boolean"},
        "any": {},
    }
    return {
        "type": "object",
        "properties": {
            name: schema_types[type_name] for name, type_name in properties.items()
        },
        "required": required,
        "additionalProperties": False,
    }


def run_client(server, action):
    async def run():
        async with Client(server) as client:
            return await action(client)

    return asyncio.run(run())


def tool_names(server):
    return run_client(server, lambda client: _tool_names(client))


async def _tool_names(client):
    return {tool.name for tool in (await client.list_tools()).tools}


def call_tool(server, name, arguments=None):
    return run_client(server, lambda client: client.call_tool(name, arguments or {}))


def call_text(server, name, arguments=None):
    result = call_tool(server, name, arguments)
    assert result.is_error is False
    return result.content[0].text


def install_append_barrier(monkeypatch, rel):
    import obsidian_vault_mcp

    barrier = threading.Barrier(2)
    original_append = obsidian_vault_mcp.Vault._append_sync
    arrivals = [0]
    arrivals_lock = threading.Lock()

    def synchronized_append(vault, path, text, initial=None):
        if path == rel:
            with arrivals_lock:
                arrivals[0] += 1
            barrier.wait(timeout=5)
        return original_append(vault, path, text, initial)

    monkeypatch.setattr(
        obsidian_vault_mcp.Vault, "_append_sync", synchronized_append
    )
    return lambda: arrivals[0]


async def concurrent_calls_across_servers(servers, name, arguments):
    async def call(server, arguments_for_call):
        async with Client(server) as client:
            return await client.call_tool(name, arguments_for_call)

    return await asyncio.gather(
        *(
            call(servers[index], item)
            for index, item in enumerate(arguments)
        )
    )


def install_competing_destination_write(monkeypatch, target_path, relative_path):
    import obsidian_vault_mcp

    injected = False
    original_write = obsidian_vault_mcp.Vault.write
    original_create = obsidian_vault_mcp.Vault.create

    def inject_if_target(rel):
        nonlocal injected
        if rel == relative_path and not injected:
            target_path.write_text("concurrent writer", encoding="utf-8")
            injected = True

    async def competing_write(vault, rel, content):
        inject_if_target(rel)
        return await original_write(vault, rel, content)

    async def competing_create(vault, rel, data):
        inject_if_target(rel)
        return await original_create(vault, rel, data)

    monkeypatch.setattr(obsidian_vault_mcp.Vault, "write", competing_write)
    monkeypatch.setattr(obsidian_vault_mcp.Vault, "create", competing_create)


def test_in_process_client_lists_tools(tmp_path):
    server = create_server(str(tmp_path))
    assert "read_note" in tool_names(server)


def test_stdio_entrypoint_serves_discovery_and_tool_list(tmp_path):
    parameters = StdioServerParameters(
        command=sys.executable,
        args=[str(Path(__file__).resolve().parents[1] / "obsidian_vault_mcp.py"),
              "--vault", str(tmp_path)],
        cwd=str(Path(__file__).resolve().parents[1]),
    )

    async def connect(client):
        tools = await client.list_tools()
        return client.protocol_version, {tool.name for tool in tools.tools}

    version, names = run_client(parameters, connect)

    assert version == "2026-07-28"
    assert len(names) == 14
    assert "search_vault" in names
    assert "create_file" not in names


def test_catalog_retains_all_legacy_tools_and_adds_create_file(tmp_path):
    server = create_server(str(tmp_path), allow_writes=True, allow_dangerous=True)

    async def tools_by_name(client):
        return {tool.name: tool for tool in (await client.list_tools()).tools}

    tools = run_client(server, tools_by_name)
    assert set(tools) == OLD_TOOLS | {"create_file"}
    for name, (properties, required) in LEGACY_TOOL_INPUTS.items():
        assert tools[name].input_schema == expected_input_schema(properties, required)


def test_tools_publish_titles_annotations_and_file_output_schema(tmp_path):
    server = create_server(
        str(tmp_path), allow_writes=True, allow_dangerous=True
    )

    async def tools_by_name(client):
        return {tool.name: tool for tool in (await client.list_tools()).tools}

    tools = run_client(server, tools_by_name)

    assert tools["search_vault"].title == "Search vault"
    assert tools["search_vault"].annotations.read_only_hint is True
    assert tools["create_file"].annotations.read_only_hint is False
    assert tools["create_file"].annotations.destructive_hint is False
    assert tools["write_note"].annotations.read_only_hint is False
    assert tools["write_note"].annotations.destructive_hint is True
    assert tools["delete_note"].annotations.read_only_hint is False
    assert tools["delete_note"].annotations.destructive_hint is True
    assert tools["create_file"].input_schema == CREATE_FILE_INPUT_SCHEMA
    assert tools["create_file"].output_schema == CREATE_FILE_OUTPUT_SCHEMA


def test_write_and_dangerous_flags_filter_catalog_independently(tmp_path):
    read_only = create_server(str(tmp_path))
    writable = create_server(str(tmp_path), allow_writes=True)
    dangerous = create_server(
        str(tmp_path), allow_writes=True, allow_dangerous=True
    )

    assert len(tool_names(read_only)) == 14
    assert "create_file" not in tool_names(read_only)
    assert len(tool_names(writable)) == 29
    assert "delete_note" not in tool_names(writable)
    assert len(tool_names(dangerous)) == 30


def test_create_file_writes_utf8_and_base64_and_returns_direct_uri(tmp_path):
    server = create_server(str(tmp_path), allow_writes=True)
    text_result = call_tool(
        server,
        "create_file",
        {"path": "Assets/my note.txt", "content": "olá", "encoding": "utf-8"},
    )
    binary = b"\x89PNG\r\n\x1a\n\x00\xff"
    binary_result = call_tool(
        server,
        "create_file",
        {
            "path": "Assets/image.png",
            "content": base64.b64encode(binary).decode("ascii"),
            "encoding": "base64",
        },
    )

    assert (tmp_path / "Assets/my note.txt").read_bytes() == "olá".encode()
    assert (tmp_path / "Assets/image.png").read_bytes() == binary
    assert text_result.structured_content["path"] == "Assets/my note.txt"
    assert text_result.structured_content["size_bytes"] == len("olá".encode())
    assert text_result.structured_content["uri"] == (
        "obsidian://open?path=" + quote(str(tmp_path / "Assets/my note.txt"))
    )
    assert binary_result.structured_content["path"] == "Assets/image.png"


@pytest.mark.parametrize(
    "path", ["note.md", "note.MARKDOWN", ".md", ".markdown"]
)
def test_create_file_refuses_markdown_extensions(tmp_path, path):
    server = create_server(str(tmp_path), allow_writes=True)

    result = call_tool(
        server,
        "create_file",
        {"path": path, "content": "not a note", "encoding": "utf-8"},
    )

    assert result.is_error is True
    assert not (tmp_path / path).exists()


def test_create_file_refuses_existing_destination(tmp_path):
    server = create_server(str(tmp_path), allow_writes=True)
    target = tmp_path / "asset.json"
    target.write_text('{"existing":true}', encoding="utf-8")

    result = call_tool(
        server,
        "create_file",
        {"path": "asset.json", "content": "{}", "encoding": "utf-8"},
    )

    assert result.is_error is True
    assert target.read_text(encoding="utf-8") == '{"existing":true}'


def test_create_file_rejects_malformed_base64(tmp_path):
    server = create_server(str(tmp_path), allow_writes=True)

    result = call_tool(
        server,
        "create_file",
        {"path": "asset.bin", "content": "%%%invalid%%%", "encoding": "base64"},
    )

    assert result.is_error is True
    assert not (tmp_path / "asset.bin").exists()


@pytest.mark.parametrize(
    ("relative", "expected_message"),
    [
        (True, "Unsafe vault-relative path"),
        (False, "Absolute paths are not allowed"),
    ],
)
def test_create_file_refuses_paths_outside_vault(
    tmp_path, relative, expected_message
):
    server = create_server(str(tmp_path), allow_writes=True)
    outside = tmp_path.parent / f"{tmp_path.name}-outside.txt"
    outside.unlink(missing_ok=True)
    path = "../" + outside.name if relative else str(outside)

    result = call_tool(
        server,
        "create_file",
        {"path": path, "content": "outside", "encoding": "utf-8"},
    )

    assert result.is_error is True
    assert expected_message in result.content[0].text
    assert not outside.exists()


@pytest.mark.parametrize("path", [".obsidian/new.json", ".git/config-copy.txt", ".trash/new.bin"])
def test_create_file_refuses_internal_vault_directories(tmp_path, path):
    server = create_server(str(tmp_path), allow_writes=True)

    result = call_tool(
        server,
        "create_file",
        {"path": path, "content": "data", "encoding": "utf-8"},
    )

    assert result.is_error is True
    assert not (tmp_path / path).exists()


def test_read_tool_refuses_symlink_escaping_vault(tmp_path):
    outside = tmp_path.parent / f"{tmp_path.name}-outside.md"
    outside.write_text("secret", encoding="utf-8")
    try:
        (tmp_path / "escape.md").symlink_to(outside)
    except OSError as exc:
        pytest.skip(f"symlink creation unavailable: {exc}")
    server = create_server(str(tmp_path))

    result = call_tool(server, "read_note", {"path": "escape.md"})

    assert result.is_error is True
    assert "Cannot safely read file" in result.content[0].text
    assert "secret" not in result.content[0].text


def test_create_file_refuses_symlink_parent_escaping_vault(tmp_path):
    outside = tmp_path.parent / f"{tmp_path.name}-outside"
    outside.mkdir()
    existing = outside / "existing.txt"
    existing.write_text("unchanged", encoding="utf-8")
    try:
        (tmp_path / "external").symlink_to(outside, target_is_directory=True)
    except OSError as exc:
        pytest.skip(f"symlink creation unavailable: {exc}")
    server = create_server(str(tmp_path), allow_writes=True)

    result = call_tool(
        server,
        "create_file",
        {"path": "external/new.txt", "content": "outside", "encoding": "utf-8"},
    )

    assert result.is_error is True
    assert existing.read_text(encoding="utf-8") == "unchanged"
    assert not (outside / "new.txt").exists()


@pytest.mark.parametrize(
    ("tool_name", "arguments"),
    [
        (
            "create_file",
            {
                "path": "raced/new.txt",
                "content": "blocked",
                "encoding": "utf-8",
            },
        ),
        ("write_note", {"path": "raced/new.md", "content": "blocked"}),
    ],
)
def test_file_write_rejects_parent_swapped_to_symlink_before_open(
    tmp_path, monkeypatch, tool_name, arguments
):
    import obsidian_vault_mcp

    outside = tmp_path.parent / f"{tmp_path.name}-raced-outside"
    outside.mkdir()
    (tmp_path / "raced").mkdir()
    original_open_directory = obsidian_vault_mcp.Vault._open_directory
    swapped = False

    def racing_open_directory(vault, parts, *, create=False):
        nonlocal swapped
        if parts == ("raced",) and not swapped:
            (tmp_path / "raced").rename(tmp_path / "raced-before-swap")
            (tmp_path / "raced").symlink_to(outside, target_is_directory=True)
            swapped = True
        return original_open_directory(vault, parts, create=create)

    monkeypatch.setattr(
        obsidian_vault_mcp.Vault, "_open_directory", racing_open_directory
    )
    server = create_server(str(tmp_path), allow_writes=True)

    result = call_tool(server, tool_name, arguments)

    assert swapped is True
    assert result.is_error is True
    assert "Cannot safely traverse vault directory" in result.content[0].text
    assert not (outside / Path(arguments["path"]).name).exists()


def test_non_markdown_files_are_not_in_markdown_listing_or_search(tmp_path):
    (tmp_path / "note.md").write_text("needle", encoding="utf-8")
    server = create_server(str(tmp_path), allow_writes=True)
    created = call_tool(
        server,
        "create_file",
        {"path": "asset.json", "content": '{"needle":true}', "encoding": "utf-8"},
    )
    assert created.is_error is False
    assert (tmp_path / "asset.json").read_text(encoding="utf-8") == '{"needle":true}'

    listed = call_tool(server, "list_files")
    matches = call_tool(server, "search_vault", {"query": "needle"})

    assert "note.md" in listed.content[0].text
    assert "asset.json" not in listed.content[0].text
    assert "note.md" in matches.content[0].text
    assert "asset.json" not in matches.content[0].text


def test_write_tool_is_rejected_when_writes_are_disabled(tmp_path):
    server = create_server(str(tmp_path))

    result = call_tool(
        server,
        "create_file",
        {"path": "asset.txt", "content": "text", "encoding": "utf-8"},
    )

    assert result.is_error is True
    assert not (tmp_path / "asset.txt").exists()


def test_disabled_tool_cannot_be_called_directly(tmp_path):
    server = create_server(str(tmp_path), disabled={"list_files"})

    result = call_tool(server, "list_files")

    assert result.is_error is True


def test_read_discovery_tools_cover_notes_links_tags_canvas_and_search(tmp_path):
    notes = tmp_path / "Notes"
    notes.mkdir()
    (notes / "alpha.md").write_text(
        "---\ntags: [work, planning]\nstatus: active\n---\n"
        "# Alpha\nneedle [[Beta]]\n## Details\nbody",
        encoding="utf-8",
    )
    (notes / "Beta.md").write_text("# Beta\nlinked [[Alpha]]", encoding="utf-8")
    (notes / "orphan.md").write_text("# Orphan\nnothing here", encoding="utf-8")
    (tmp_path / "board.canvas").write_text('{"nodes":[],"edges":[]}', encoding="utf-8")
    (tmp_path / "raw.json").write_text('{"raw":true}', encoding="utf-8")
    server = create_server(str(tmp_path))

    assert "Notes" in call_text(server, "list_folders")
    assert "Notes/alpha.md" in call_text(server, "list_files", {"folder": "Notes"})
    assert "needle" in call_text(server, "search_vault", {"query": "needle"})
    assert "needle" in call_text(
        server, "regex_search", {"pattern": "needle", "flags": "i"}
    )
    assert "Beta.md" in call_text(server, "get_outgoing_links", {"path": "Notes/alpha"})
    assert "Notes/alpha.md" in call_text(server, "get_backlinks", {"path": "Beta"})
    assert "work" in call_text(server, "list_tags")
    assert "Notes/alpha.md" in call_text(
        server, "notes_by_tag", {"tag": "planning"}
    )
    assert "Notes/alpha.md" in call_text(server, "recent_notes", {"days": 7})
    assert "Notes/orphan.md" in call_text(server, "find_orphans")
    assert "nodes" in call_text(server, "read_canvas", {"path": "board.canvas"})
    assert '"raw":true' in call_text(server, "read_canvas", {"path": "raw.json"})

    metadata = call_text(server, "get_metadata", {"path": "Notes/alpha.md"})
    assert '"status": "active"' in metadata
    assert "## Details" in metadata


def test_note_editing_tools_keep_frontmatter_and_daily_note_behaviors(tmp_path):
    server = create_server(str(tmp_path), allow_writes=True)
    call_text(server, "write_note", {"path": "work", "content": "# Work\n## Plan\nstart"})
    call_text(server, "append_note", {"path": "work", "text": "next"})
    call_text(
        server,
        "insert_under_heading",
        {"path": "work.md", "heading": "Plan", "text": "inserted"},
    )
    call_text(
        server,
        "replace_in_note",
        {"path": "work.md", "find": "start", "replace": "started"},
    )
    call_text(
        server,
        "set_frontmatter",
        {"path": "work.md", "key": "status", "value": "active"},
    )
    call_text(server, "add_tag", {"path": "work.md", "tag": "project"})
    assert "work.md" in call_text(server, "notes_by_tag", {"tag": "project"})
    call_text(server, "remove_tag", {"path": "work.md", "tag": "project"})
    call_text(server, "append_to_daily_note", {"text": "daily entry"})

    content = (tmp_path / "work.md").read_text(encoding="utf-8")
    today = __import__("datetime").date.today().isoformat()
    assert 'status: "active"' in content
    assert "started" in content
    assert "inserted" in content
    assert "next" in content
    assert "project" not in content
    assert "daily entry" in (tmp_path / f"{today}.md").read_text(encoding="utf-8")


def test_concurrent_append_note_calls_do_not_lose_content(tmp_path, monkeypatch):
    (tmp_path / "note.md").write_text("base", encoding="utf-8")
    servers = [
        create_server(str(tmp_path), allow_writes=True),
        create_server(str(tmp_path), allow_writes=True),
    ]
    append_calls = install_append_barrier(monkeypatch, "note.md")

    results = asyncio.run(
        concurrent_calls_across_servers(
            servers,
            "append_note",
            [
                {"path": "note.md", "text": "first"},
                {"path": "note.md", "text": "second"},
            ],
        )
    )

    assert all(result.is_error is False for result in results)
    assert append_calls() == 2
    assert (tmp_path / "note.md").read_text(encoding="utf-8").splitlines() in [
        ["base", "first", "second"],
        ["base", "second", "first"],
    ]


def test_concurrent_daily_note_appends_do_not_lose_content(tmp_path, monkeypatch):
    today = date.today().isoformat()
    daily_path = f"{today}.md"
    (tmp_path / daily_path).write_text(
        f"# {today}\n\nbase", encoding="utf-8"
    )
    servers = [
        create_server(str(tmp_path), allow_writes=True),
        create_server(str(tmp_path), allow_writes=True),
    ]
    append_calls = install_append_barrier(monkeypatch, daily_path)

    results = asyncio.run(
        concurrent_calls_across_servers(
            servers,
            "append_to_daily_note",
            [{"text": "first"}, {"text": "second"}],
        )
    )

    assert all(result.is_error is False for result in results)
    assert append_calls() == 2
    content = (tmp_path / daily_path).read_text(encoding="utf-8")
    lines = content.splitlines()
    assert lines[0] == f"# {today}"
    assert lines[:3] == [f"# {today}", "", "base"]
    assert lines[3:] in [["first", "second"], ["second", "first"]]


def test_write_note_reports_create_then_update(tmp_path):
    server = create_server(str(tmp_path), allow_writes=True)

    created = call_text(
        server, "write_note", {"path": "entry.md", "content": "first"}
    )
    updated = call_text(
        server, "write_note", {"path": "entry.md", "content": "second"}
    )

    assert created == "Created entry.md"
    assert updated == "Updated entry.md"


def test_note_move_copy_folder_and_open_tools(tmp_path, monkeypatch):
    import obsidian_vault_mcp

    opened = []
    monkeypatch.setattr(
        obsidian_vault_mcp,
        "open_with_default_app",
        lambda path: opened.append(Path(path)),
    )
    server = create_server(str(tmp_path), allow_writes=True)
    call_text(server, "create_folder", {"path": "Projects"})
    call_text(server, "write_note", {"path": "source", "content": "# Source"})
    assert "Opened" in call_text(server, "open_note", {"path": "source.md"})
    assert len(opened) == 1
    assert opened[0].parent.name == ".mcp-open"
    assert opened[0].read_text(encoding="utf-8") == "# Source"
    missing = call_tool(server, "open_note", {"path": "nope.md"})
    assert missing.is_error is True
    assert len(opened) == 1
    call_text(server, "copy_note", {"from": "source.md", "to": "Projects/copy"})
    call_text(server, "move_note", {"from": "source.md", "to": "Projects/moved"})

    assert not (tmp_path / "source.md").exists()
    assert (tmp_path / "Projects/copy.md").read_text(encoding="utf-8") == "# Source"
    assert (tmp_path / "Projects/moved.md").read_text(encoding="utf-8") == "# Source"


def test_open_note_handoff_keeps_the_opened_file_descriptor_stable(
    tmp_path, monkeypatch
):
    import obsidian_vault_mcp

    note = tmp_path / "source.md"
    note.write_text("# Original", encoding="utf-8")
    outside = tmp_path.parent / f"{tmp_path.name}-outside.md"
    outside.write_text("# Outside", encoding="utf-8")
    captured = []

    def controlled_launcher(command, **kwargs):
        launcher = "open" if sys.platform == "darwin" else "xdg-open"
        assert command[0] == launcher
        stable_path = Path(command[1])
        assert stable_path.parent.name == ".mcp-open"
        note.rename(tmp_path / "source-original.md")
        try:
            note.symlink_to(outside)
        except OSError as exc:
            pytest.skip(f"symlink creation unavailable: {exc}")
        captured.append(stable_path.read_text(encoding="utf-8"))
        return None

    monkeypatch.setattr(
        obsidian_vault_mcp.subprocess, "Popen", controlled_launcher
    )
    server = create_server(str(tmp_path))

    assert "Opened" in call_text(server, "open_note", {"path": "source.md"})
    assert captured == ["# Original"]
    assert outside.read_text(encoding="utf-8") == "# Outside"


def test_copy_note_does_not_replace_a_concurrently_created_destination(
    tmp_path, monkeypatch
):
    (tmp_path / "source.md").write_text("# Source", encoding="utf-8")
    destination = tmp_path / "destination.md"
    server = create_server(str(tmp_path), allow_writes=True)
    install_competing_destination_write(
        monkeypatch, destination, "destination.md"
    )

    result = call_tool(
        server,
        "copy_note",
        {"from": "source.md", "to": "destination.md"},
    )

    assert result.is_error is True
    assert destination.read_text(encoding="utf-8") == "concurrent writer"


def test_copy_note_overwrite_requires_explicit_permission(tmp_path):
    server = create_server(str(tmp_path), allow_writes=True)
    (tmp_path / "source.md").write_text("# Source", encoding="utf-8")
    destination = tmp_path / "destination.md"
    destination.write_text("existing", encoding="utf-8")

    denied = call_tool(
        server,
        "copy_note",
        {"from": "source.md", "to": "destination.md"},
    )
    assert denied.is_error is True
    assert destination.read_text(encoding="utf-8") == "existing"

    response = call_text(
        server,
        "copy_note",
        {"from": "source.md", "to": "destination.md", "overwrite": True},
    )
    assert "overwritten" in response
    assert destination.read_text(encoding="utf-8") == "# Source"


def test_split_note_skips_a_concurrently_created_destination(tmp_path, monkeypatch):
    (tmp_path / "source.md").write_text(
        "# Section\nsource body\n", encoding="utf-8"
    )
    destination = tmp_path / "Section.md"
    server = create_server(str(tmp_path), allow_writes=True)
    install_competing_destination_write(monkeypatch, destination, "Section.md")

    result = call_tool(server, "split_note", {"path": "source.md", "level": 1})

    assert result.is_error is False
    assert "Skipped (already exist): 1" in result.content[0].text
    assert destination.read_text(encoding="utf-8") == "concurrent writer"


def test_section_copy_move_and_note_split_tools(tmp_path):
    server = create_server(str(tmp_path), allow_writes=True)
    (tmp_path / "source.md").write_text(
        "# Alpha\nalpha body\n# Beta\nbeta body\n", encoding="utf-8"
    )
    (tmp_path / "split.md").write_text(
        "# One\none body\n# Two\ntwo body\n", encoding="utf-8"
    )

    call_text(
        server,
        "copy_section",
        {"from": "source.md", "heading": "Alpha", "to": "copy.md"},
    )
    call_text(
        server,
        "move_section",
        {"from": "source.md", "heading": "Beta", "to": "moved.md"},
    )
    split = call_text(server, "split_note", {"path": "split.md", "level": 1})

    assert "Alpha" in (tmp_path / "copy.md").read_text(encoding="utf-8")
    assert "Beta" in (tmp_path / "moved.md").read_text(encoding="utf-8")
    assert "beta body" not in (tmp_path / "source.md").read_text(encoding="utf-8")
    assert "One.md" in split
    assert "Two.md" in split
    assert (tmp_path / "One.md").read_text(encoding="utf-8") == "# One\none body\n"
    assert (tmp_path / "Two.md").read_text(encoding="utf-8") == "# Two\ntwo body\n"
    assert (tmp_path / "split.md").read_text(encoding="utf-8") == (
        "# One\none body\n# Two\ntwo body\n"
    )


@pytest.mark.parametrize("tool_name", ["copy_section", "move_section"])
def test_section_transfer_preserves_trailing_markdown_whitespace(
    tmp_path, tool_name
):
    server = create_server(str(tmp_path), allow_writes=True)
    source = tmp_path / "source.md"
    source.write_text(
        "# Source\nline with hard break  \n\n# Next\nnext body\n",
        encoding="utf-8",
    )

    call_text(
        server,
        tool_name,
        {"from": "source.md", "heading": "Source", "to": "target.md"},
    )

    assert (tmp_path / "target.md").read_text(encoding="utf-8") == (
        "# Source\nline with hard break  \n\n"
    )
    if tool_name == "move_section":
        assert "# Source" not in source.read_text(encoding="utf-8")


@pytest.mark.parametrize("tool_name", ["copy_section", "move_section"])
def test_cross_note_section_transfer_preserves_crlf_bytes(tmp_path, tool_name):
    server = create_server(str(tmp_path), allow_writes=True)
    source = tmp_path / "source.md"
    original = b"# Source\r\nline with hard break  \r\n\r\n# Next\r\nnext body\r\n"
    source.write_bytes(original)

    call_text(
        server,
        tool_name,
        {"from": "source.md", "heading": "Source", "to": "target.md"},
    )

    assert (tmp_path / "target.md").read_bytes() == (
        b"# Source\r\nline with hard break  \r\n\r\n"
    )
    expected_source = (
        b"# Next\r\nnext body\r\n"
        if tool_name == "move_section"
        else original
    )
    assert source.read_bytes() == expected_source


def test_move_section_within_same_note_preserves_and_repositions_section(tmp_path):
    server = create_server(str(tmp_path), allow_writes=True)
    note = tmp_path / "same.md"
    note.write_text(
        "# Source\nsource body\n# Target\ntarget body\n",
        encoding="utf-8",
    )

    response = call_text(
        server,
        "move_section",
        {
            "from": "same.md",
            "heading": "Source",
            "to": "same.md",
            "under_heading": "Target",
        },
    )

    content = note.read_text(encoding="utf-8")
    assert "Moved section" in response
    assert content.count("# Source") == 1
    assert content.index("# Target") < content.index("# Source")
    assert content.index("target body") < content.index("source body")


def test_same_note_section_move_preserves_crlf_and_trailing_whitespace(tmp_path):
    server = create_server(str(tmp_path), allow_writes=True)
    note = tmp_path / "crlf.md"
    original = (
        b"# Source\r\nline with hard break  \r\n\r\n"
        b"# Target\r\ntarget body\r\n"
    )
    note.write_bytes(original)

    call_text(
        server,
        "move_section",
        {
            "from": "crlf.md",
            "heading": "Source",
            "to": "crlf.md",
            "under_heading": "Target",
        },
    )

    assert note.read_bytes() == (
        b"# Target\r\ntarget body\r\n"
        b"# Source\r\nline with hard break  \r\n\r\n"
    )


def test_section_move_refuses_invalid_utf8_and_preserves_bytes(tmp_path):
    server = create_server(str(tmp_path), allow_writes=True)
    note = tmp_path / "invalid.md"
    original = b"# Source\n\xff\xfe\n# Target\ntarget body\n"
    note.write_bytes(original)

    result = call_tool(
        server,
        "move_section",
        {
            "from": "invalid.md",
            "heading": "Source",
            "to": "invalid.md",
            "under_heading": "Target",
        },
    )

    assert result.is_error is True
    assert note.read_bytes() == original


def test_move_section_detects_same_file_aliases(tmp_path):
    server = create_server(str(tmp_path), allow_writes=True)
    source = tmp_path / "source.md"
    source.write_text("# Source\nsource body\n# Target\ntarget body\n", encoding="utf-8")
    try:
        os.link(source, tmp_path / "alias.md")
    except OSError as exc:
        pytest.skip(f"hard links unavailable: {exc}")

    result = call_tool(
        server,
        "move_section",
        {
            "from": "source.md",
            "heading": "Source",
            "to": "alias.md",
            "under_heading": "Target",
        },
    )

    assert result.is_error is True
    assert "hard-link alias" in result.content[0].text
    original = "# Source\nsource body\n# Target\ntarget body\n"
    assert source.read_text(encoding="utf-8") == original
    assert (tmp_path / "alias.md").read_text(encoding="utf-8") == original


def test_delete_note_requires_both_flags_and_moves_note_to_trash(tmp_path):
    (tmp_path / "note.md").write_text("# Note", encoding="utf-8")
    denied = create_server(str(tmp_path), allow_writes=True)
    denied_result = call_tool(denied, "delete_note", {"path": "note.md"})
    assert denied_result.is_error is True
    assert (tmp_path / "note.md").exists()

    dangerous_without_writes = create_server(str(tmp_path), allow_dangerous=True)
    assert "delete_note" not in tool_names(dangerous_without_writes)
    dangerous_result = call_tool(
        dangerous_without_writes, "delete_note", {"path": "note.md"}
    )
    assert dangerous_result.is_error is True
    assert (tmp_path / "note.md").exists()

    enabled = create_server(
        str(tmp_path), allow_writes=True, allow_dangerous=True
    )
    response = call_text(enabled, "delete_note", {"path": "note.md"})

    assert "note.md" in response
    assert not (tmp_path / "note.md").exists()
    assert (tmp_path / ".trash" / "note.md").exists()


def test_concurrent_delete_note_with_same_basename_preserves_both(tmp_path, monkeypatch):
    import obsidian_vault_mcp

    (tmp_path / "first").mkdir()
    (tmp_path / "second").mkdir()
    (tmp_path / "first" / "note.md").write_text("first note", encoding="utf-8")
    (tmp_path / "second" / "note.md").write_text("second note", encoding="utf-8")
    server = create_server(
        str(tmp_path), allow_writes=True, allow_dangerous=True
    )
    barrier = threading.Barrier(2)
    original_rename_no_replace = obsidian_vault_mcp.Vault.rename_no_replace

    async def synchronize_first_destination(
        vault, source, destination, **kwargs
    ):
        if Path(destination).name == "note.md":
            await asyncio.to_thread(barrier.wait, 5)
        return await original_rename_no_replace(
            vault, source, destination, **kwargs
        )

    monkeypatch.setattr(
        obsidian_vault_mcp.Vault,
        "rename_no_replace",
        synchronize_first_destination,
    )

    async def delete_both():
        async def delete(path):
            async with Client(server) as client:
                return await client.call_tool(
                    "delete_note", {"path": path}
                )

        return await asyncio.gather(
            delete("first/note.md"),
            delete("second/note.md"),
        )

    results = asyncio.run(delete_both())
    trashed = sorted((tmp_path / ".trash").glob("note*.md"))

    assert all(result.is_error is False for result in results)
    assert len(trashed) == 2
    assert {path.read_text(encoding="utf-8") for path in trashed} == {
        "first note",
        "second note",
    }


def test_section_without_final_newline_does_not_merge_destination_heading(tmp_path):
    server = create_server(str(tmp_path), allow_writes=True)
    (tmp_path / "target.md").write_text(
        "# Top\ntop\n# Other\nother\n", encoding="utf-8"
    )
    (tmp_path / "source.md").write_text("# B\nbeta", encoding="utf-8")

    call_text(
        server,
        "copy_section",
        {
            "from": "source.md",
            "heading": "B",
            "to": "target.md",
            "under_heading": "Top",
        },
    )

    assert (tmp_path / "target.md").read_text(encoding="utf-8") == (
        "# Top\ntop\n# B\nbeta\n# Other\nother\n"
    )


def test_same_note_section_without_final_newline_does_not_merge_headings(tmp_path):
    server = create_server(str(tmp_path), allow_writes=True)
    note = tmp_path / "note.md"
    note.write_text(
        "# Top\ntop\n# Other\nother\n# B\nbeta", encoding="utf-8"
    )

    call_text(
        server,
        "move_section",
        {
            "from": "note.md",
            "heading": "B",
            "to": "note.md",
            "under_heading": "Top",
        },
    )

    assert note.read_text(encoding="utf-8") == (
        "# Top\ntop\n# B\nbeta\n# Other\nother\n"
    )


def test_move_note_refuses_existing_destination(tmp_path):
    server = create_server(str(tmp_path), allow_writes=True)
    (tmp_path / "one.md").write_text("one", encoding="utf-8")
    (tmp_path / "two.md").write_text("two", encoding="utf-8")

    result = call_tool(server, "move_note", {"from": "one.md", "to": "two.md"})

    assert result.is_error is True
    assert (tmp_path / "one.md").read_text(encoding="utf-8") == "one"
    assert (tmp_path / "two.md").read_text(encoding="utf-8") == "two"


def test_frontmatter_and_tags_preserve_crlf_and_leading_blank_lines(tmp_path):
    server = create_server(str(tmp_path), allow_writes=True)
    note = tmp_path / "crlf.md"
    original = b"\r\n# Body\r\ntext\r\n"
    note.write_bytes(original)

    call_text(
        server, "set_frontmatter", {"path": "crlf.md", "key": "status", "value": "active"}
    )
    call_text(server, "add_tag", {"path": "crlf.md", "tag": "work"})

    assert note.read_bytes() == (
        b'---\r\nstatus: "active"\r\ntags:\r\n  - work\r\n---\r\n'
        b"\r\n# Body\r\ntext\r\n"
    )


def test_split_note_preserves_crlf_and_hard_break_spaces(tmp_path):
    server = create_server(str(tmp_path), allow_writes=True)
    source = tmp_path / "split.md"
    original = b"# One\r\none  \r\n# Two\r\ntwo\r\n"
    source.write_bytes(original)

    result = call_text(server, "split_note", {"path": "split.md", "level": 1})

    assert "One.md" in result and "Two.md" in result
    assert (tmp_path / "One.md").read_bytes() == b"# One\r\none  \r\n"
    assert (tmp_path / "Two.md").read_bytes() == b"# Two\r\ntwo\r\n"
    assert source.read_bytes() == original


def test_split_note_disambiguates_in_run_filename_collisions(tmp_path):
    server = create_server(str(tmp_path), allow_writes=True)
    (tmp_path / "collision.md").write_text(
        "# A:B\none\n# A?B\ntwo\n", encoding="utf-8"
    )

    result = call_text(server, "split_note", {"path": "collision.md", "level": 1})

    assert "A B.md" in result
    assert "A B (2).md" in result
    assert (tmp_path / "A B.md").read_text(encoding="utf-8") == "# A:B\none\n"
    assert (tmp_path / "A B (2).md").read_text(encoding="utf-8") == "# A?B\ntwo\n"


@pytest.mark.parametrize(
    ("content", "expected"),
    [
        ("# Top\nbody\n# Other\nother\n", "# Top\nbody\nadded\n# Other\nother\n"),
        ("# Top\nbody\n", "# Top\nbody\nadded\n"),
    ],
)
def test_insert_under_heading_is_byte_exact(tmp_path, content, expected):
    server = create_server(str(tmp_path), allow_writes=True)
    (tmp_path / "note.md").write_text(content, encoding="utf-8")

    call_text(
        server,
        "insert_under_heading",
        {"path": "note.md", "heading": "Top", "text": "added"},
    )

    assert (tmp_path / "note.md").read_text(encoding="utf-8") == expected


def test_copy_section_rejects_unknown_under_heading(tmp_path):
    server = create_server(str(tmp_path), allow_writes=True)
    (tmp_path / "source.md").write_text("# A\nalpha\n", encoding="utf-8")
    target = tmp_path / "target.md"
    target.write_text("# Top\ntop\n", encoding="utf-8")

    result = call_tool(
        server,
        "copy_section",
        {"from": "source.md", "heading": "A", "to": "target.md", "under_heading": "Nope"},
    )

    assert result.is_error is True
    assert "Heading \"Nope\" not found" in result.content[0].text
    assert target.read_text(encoding="utf-8") == "# Top\ntop\n"


@pytest.mark.parametrize(
    ("tool", "arguments"),
    [
        ("write_note", {"path": ".obsidian/evil.md", "content": "x"}),
        ("append_note", {"path": ".git/hooks/evil.md", "text": "x"}),
        ("create_folder", {"path": ".mcp-locks/evil"}),
        ("create_file", {"path": ".trash/evil.bin", "content": "x", "encoding": "utf-8"}),
    ],
)
def test_write_tools_reject_internal_vault_folders(tmp_path, tool, arguments):
    server = create_server(str(tmp_path), allow_writes=True)
    result = call_tool(server, tool, arguments)
    assert result.is_error is True
    assert "internal vault folders" in result.content[0].text


@pytest.mark.parametrize(
    ("tool", "arguments"),
    [
        ("replace_in_note", {"path": "bad.md", "find": "Head", "replace": "X"}),
        ("set_frontmatter", {"path": "bad.md", "key": "status", "value": "x"}),
        ("add_tag", {"path": "bad.md", "tag": "x"}),
        ("remove_tag", {"path": "bad.md", "tag": "x"}),
        ("insert_under_heading", {"path": "bad.md", "heading": "Head", "text": "x"}),
        ("copy_section", {"from": "bad.md", "heading": "Head", "to": "copy.md"}),
        ("move_section", {"from": "bad.md", "heading": "Head", "to": "moved.md"}),
        ("split_note", {"path": "bad.md", "level": 1}),
        ("copy_note", {"from": "bad.md", "to": "copied.md"}),
    ],
)
def test_rewrite_tools_refuse_invalid_utf8_and_preserve_bytes(tmp_path, tool, arguments):
    server = create_server(str(tmp_path), allow_writes=True)
    note = tmp_path / "bad.md"
    original = b"# Head\n\xff\xfe\n"
    note.write_bytes(original)

    result = call_tool(server, tool, arguments)

    assert result.is_error is True
    assert "not valid UTF-8" in result.content[0].text
    assert note.read_bytes() == original


def test_imported_module_is_the_checkout_copy():
    import obsidian_vault_mcp

    expected_root = Path(__file__).resolve().parents[1]
    assert Path(obsidian_vault_mcp.__file__).resolve().is_relative_to(expected_root)


def test_append_note_creates_missing_parent_folders(tmp_path):
    server = create_server(str(tmp_path), allow_writes=True)

    call_text(server, "append_note", {"path": "a/b/c.md", "text": "hello"})

    assert (tmp_path / "a/b/c.md").read_text(encoding="utf-8") == "hello"


def test_append_preserves_crlf_without_trailing_newline(tmp_path):
    server = create_server(str(tmp_path), allow_writes=True)
    note = tmp_path / "crlf.md"
    note.write_bytes(b"# CRLF\r\nbody")

    call_text(server, "append_note", {"path": "crlf.md", "text": "more"})

    assert note.read_bytes() == b"# CRLF\r\nbody\r\nmore"


def test_set_frontmatter_quotes_numeric_looking_strings(tmp_path):
    server = create_server(str(tmp_path), allow_writes=True)
    note = tmp_path / "note.md"
    note.write_text("# Body\n", encoding="utf-8")

    call_text(
        server,
        "set_frontmatter",
        {"path": "note.md", "key": "zip", "value": "01234"},
    )

    assert 'zip: "01234"' in note.read_text(encoding="utf-8")


def test_remove_last_tag_removes_tags_key(tmp_path):
    server = create_server(str(tmp_path), allow_writes=True)
    note = tmp_path / "note.md"
    note.write_text("# Body\n", encoding="utf-8")
    call_text(server, "add_tag", {"path": "note.md", "tag": "only"})

    call_text(server, "remove_tag", {"path": "note.md", "tag": "only"})

    assert "tags:" not in note.read_text(encoding="utf-8")


def test_split_note_includes_frontmatter_and_preamble_in_first_file(tmp_path):
    server = create_server(str(tmp_path), allow_writes=True)
    note = tmp_path / "note.md"
    note.write_text(
        "---\ntags: [x]\n---\nintro line\n# One\nbody\n", encoding="utf-8"
    )

    call_text(server, "split_note", {"path": "note.md", "level": 1})

    assert (tmp_path / "One.md").read_text(encoding="utf-8") == (
        "---\ntags: [x]\n---\nintro line\n# One\nbody\n"
    )


def test_move_note_failure_does_not_create_destination_folder(tmp_path):
    server = create_server(str(tmp_path), allow_writes=True)

    result = call_tool(
        server, "move_note", {"from": "missing.md", "to": "newfolder/x.md"}
    )

    assert result.is_error is True
    assert not (tmp_path / "newfolder").exists()


def test_unknown_disabled_tool_is_rejected(tmp_path):
    with pytest.raises(obsidian_vault_mcp.ToolFailure, match="Unknown --disable"):
        create_server(str(tmp_path), disabled={"delete-note"})


def test_recent_notes_honours_explicit_zero_days(tmp_path, monkeypatch):
    import obsidian_vault_mcp

    note = tmp_path / "old.md"
    note.write_text("# Old\n", encoding="utf-8")
    one_hour_ago = time.time() - 3600
    os.utime(note, (one_hour_ago, one_hour_ago))
    server = create_server(str(tmp_path))

    response = call_text(server, "recent_notes", {"days": 0})

    assert "last 0 days" in response


def test_open_note_refuses_symlink_swap_between_probe_and_link(
    tmp_path, monkeypatch
):
    note = tmp_path / "source.md"
    note.write_text("# Original", encoding="utf-8")
    outside = tmp_path.parent / f"{tmp_path.name}-open-outside.md"
    outside.write_text("# Outside", encoding="utf-8")
    original_open_directory = obsidian_vault_mcp.Vault._open_directory
    swapped = False

    def racing_open_directory(vault, parts, *, create=False):
        nonlocal swapped
        if parts == (".mcp-open",) and not swapped:
            note.rename(tmp_path / "source-before-swap.md")
            try:
                note.symlink_to(outside)
            except OSError as exc:
                pytest.skip(f"symlink creation unavailable: {exc}")
            swapped = True
        return original_open_directory(vault, parts, create=create)

    monkeypatch.setattr(
        obsidian_vault_mcp.Vault, "_open_directory", racing_open_directory
    )
    server = create_server(str(tmp_path))

    result = call_tool(server, "open_note", {"path": "source.md"})

    assert swapped is True
    assert result.is_error is True
    assert "Source changed while preparing it to open" in result.content[0].text


def test_set_frontmatter_serializes_structured_values_as_yaml_json(tmp_path):
    server = create_server(str(tmp_path), allow_writes=True)
    note = tmp_path / "note.md"
    note.write_text("# Body\n", encoding="utf-8")

    call_text(
        server,
        "set_frontmatter",
        {"path": "note.md", "key": "aliases", "value": ["a", "b"]},
    )
    call_text(
        server,
        "set_frontmatter",
        {"path": "note.md", "key": "missing", "value": None},
    )

    content = note.read_text(encoding="utf-8")
    assert 'aliases: ["a", "b"]' in content
    assert "missing: null" in content


def test_move_section_creates_reportable_backup_the_model_can_delete(tmp_path):
    server = create_server(
        str(tmp_path), allow_writes=True, allow_dangerous=True
    )
    note = tmp_path / "note.md"
    original = "# Source\nsource body\n# Target\ntarget body\n"
    note.write_text(original, encoding="utf-8")

    response = call_text(
        server,
        "move_section",
        {
            "from": "note.md",
            "heading": "Source",
            "to": "note.md",
            "under_heading": "Target",
        },
    )

    backup_line = next(
        line for line in response.splitlines() if line.startswith("Backup: ")
    )
    backup = backup_line.removeprefix("Backup: ").split(" (", 1)[0]
    backup_path = tmp_path / backup
    assert backup_path.suffix == ".bak"
    assert backup_path.read_bytes() == original.encode("utf-8")
    assert original in call_text(server, "read_note", {"path": backup})

    deleted = call_text(server, "delete_note", {"path": backup})
    assert "Trashed" in deleted
    assert not backup_path.exists()

    copy_response = call_text(
        server,
        "copy_section",
        {"from": "note.md", "heading": "Target", "to": "copy.md"},
    )
    assert "Backup:" not in copy_response


def test_failed_move_section_leaves_no_hidden_backup(tmp_path):
    server = create_server(str(tmp_path), allow_writes=True)
    (tmp_path / "source.md").write_text("# A\nalpha\n", encoding="utf-8")
    (tmp_path / "target.md").write_text("# Top\ntop\n", encoding="utf-8")

    result = call_tool(
        server,
        "move_section",
        {
            "from": "source.md",
            "heading": "A",
            "to": "target.md",
            "under_heading": "Nope",
        },
    )

    assert result.is_error is True
    assert not list(tmp_path.glob("**/*.bak"))
    assert (tmp_path / "source.md").read_text(encoding="utf-8") == "# A\nalpha\n"
