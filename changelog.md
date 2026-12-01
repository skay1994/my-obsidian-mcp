# Changelog

This file records the relationship between the original Odysseus server and
the standalone OpenCode MCP. The historical source file was named
`odysseus-vault-mcp.py`; it remains outside this repository and is not imported
or modified by this project.

## Legacy: Odysseus Obsidian Vault MCP

The original script provided 29 tools over the official Python MCP SDK's
stdio transport:

- Markdown discovery, search, note reading, metadata, backlinks, outgoing
  links, tags, recent notes, regex search, and orphan detection.
- Canvas reading and opening notes in the system's default application.
- Note writing, appending, section insertion/replacement, frontmatter and tag
  editing, daily notes, folders, move/copy/split operations, and trashing.
- `--allow-writes`, `--allow-dangerous`, and `--disable` controls.

Its server used the earlier decorator-based low-level SDK wiring.

## New: OpenCode Obsidian MCP — 0.1.0

- New standalone project using the current MCP Python SDK API and stdio.
- Targets MCP protocol revision `2026-07-28` and OpenCode's discovery flow.
- Retains the 29 existing tool names and adds `create_file` (30 tools total).
- Creates non-Markdown files inside the vault from UTF-8 or Base64 content.
- Returns a direct path and encoded Obsidian URI for each created file.
- Keeps non-Markdown files out of Markdown-only MCP listing and search.
- Preserves Markdown whitespace and line endings when copying or moving sections.
+- `move_section` keeps a hidden `.bak` backup, reports its path, and leaves
+  deletion to the model after comparison.
- Uses advisory file locks for cross-instance appends and no-replace creation for
  copy/split/trash destinations.
- Anchors Linux/macOS filesystem operations to directory descriptors and
  refuses symlink traversal to prevent path-escape races.
- Documents tool behavior, permissions, installation, and OpenCode setup.
- Reserves the `windows-support` branch for a native handle-based backend and
  Windows validation; the main branch fails closed on Windows.

This release is a new implementation, not a backwards-compatibility layer for
the old Odysseus server.
