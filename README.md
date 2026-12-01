# My Obsidian MCP

A local Model Context Protocol (MCP) server that gives an OpenCode agent
controlled access to an Obsidian vault. It runs as a Python subprocess over
stdio; it does not expose a network port or call an LLM itself.

## Who generates what

OpenCode is the MCP host. The model selected in OpenCode decides when to call
one of the tools below. This server validates the request and performs the
requested local filesystem or Obsidian action inside the configured vault.
The model generates the request and any supplied text; the MCP server does not
generate content independently.

This project uses the current MCP Python SDK API and targets MCP protocol
revision `2026-07-28`. OpenCode's default protocol negotiation discovers this
revision over stdio.

## Capabilities

- Search Markdown notes and inspect their metadata, headings, tags, links, and
  recent modification dates.
- Read Obsidian Canvas files and open notes in the local default application.
- Create, append, move, copy, split, and update notes and note sections.
- Manage tags and frontmatter.
- Create non-Markdown files, including binary files supplied as Base64.
- Protect write and delete tools with explicit command-line flags.

The existing 29 Odysseus tools are retained by name and input. `create_file`
adds the thirtieth tool. Markdown discovery/search tools continue to enumerate
Markdown notes only; a created asset is returned by its vault-relative path and
an `obsidian://open` URI for direct access.

## Requirements

- Python 3.10 or later.
- An Obsidian vault available on the same machine.
- OpenCode configured to launch local MCP servers.
- Linux or macOS with descriptor-relative, no-follow filesystem operations.

## Supported platforms

The `main` branch supports Linux and macOS. It fails closed on platforms
without race-resistant directory-relative filesystem operations. Windows is
not yet supported on main; the `windows-support` branch is reserved for its
native handle-based implementation and validation.

## Install

```bash
git clone https://github.com/skay1994/my-obsidian-mcp.git
cd my-obsidian-mcp
python -m venv .venv
source .venv/bin/activate
python -m pip install '.[test]'
```

The install provides the `obsidian-vault-mcp` command.

## Configure OpenCode

Add a local server under `mcp.servers` in the OpenCode configuration. Replace
the example paths with paths on the machine running OpenCode:

```jsonc
{
  "$schema": "https://opencode.ai/config.json",
  "mcp": {
    "servers": {
      "obsidian-vault": {
        "type": "local",
        "command": [
          "/absolute/path/my-obsidian-mcp/.venv/bin/obsidian-vault-mcp",
          "--vault",
          "/absolute/path/to/ObsidianVault",
          "--allow-writes"
        ]
      }
    }
  }
}
```

OpenCode starts the server over stdio. The server name appears in OpenCode's
MCP tool names as `obsidian-vault_<tool>`.

## Permissions

The vault path is required. By default, the server exposes read-only tools.

| Option | Effect |
| --- | --- |
| `--vault PATH` | Required root directory of the Obsidian vault. |
| `--allow-writes` | Exposes note and file creation/update tools. |
| `--allow-dangerous` | Enables `delete_note`; also requires `--allow-writes`. |
| `--disable NAME,NAME` | Hides the named tools from the advertised tool list. |

Write calls are checked again by the server even if a client tries to invoke a
tool that was not advertised. Filesystem operations are anchored to an open
vault directory and traverse each component without following symlinks;
absolute paths, traversal, and symlink paths are refused.
`delete_note` moves a note into the vault's `.trash` folder rather than
permanently removing it.

Cross-instance appends use advisory file locks, so separate MCP server
processes do not silently overwrite each other's appended text. Copy/split
destinations are created exclusively, and trash moves use no-replace names to
preserve existing trashed notes.

Example with note editing and deletion enabled:

```bash
obsidian-vault-mcp \
  --vault "/absolute/path/to/ObsidianVault" \
  --allow-writes \
  --allow-dangerous
```

## Tools

Read-only tools are available by default. Write tools require
`--allow-writes`; `delete_note` additionally requires `--allow-dangerous`.
Arguments marked optional have server defaults.

### Read and discovery

| Tool | Inputs | Purpose |
| --- | --- | --- |
| `search_vault` | `query`, `limit?` | Find matching Markdown notes and return snippets. |
| `read_note` | `path`, `offset?` | Read a note, optionally from a character offset. |
| `list_files` | `folder?` | List Markdown files, optionally below a folder. |
| `list_folders` | — | List vault folders, excluding internal folders. |
| `get_metadata` | `path` | Return frontmatter, tags, outline, timestamps, and size. |
| `get_backlinks` | `path` | Find Markdown notes linking to the target. |
| `get_outgoing_links` | `path` | List links found in a note. |
| `list_tags` | — | List tags and the number of notes using each. |
| `notes_by_tag` | `tag` | Find notes carrying a tag. |
| `recent_notes` | `days?`, `limit?` | List recently modified notes. |
| `regex_search` | `pattern`, `flags?`, `limit?` | Search Markdown note content with a Python regular expression. |
| `find_orphans` | — | Find notes without incoming or outgoing links. |
| `read_canvas` | `path` | Read the raw content of an Obsidian Canvas file. |
| `open_note` | `path` | Open a vault note in the system's default application. |

### Note and vault changes

| Tool | Inputs | Purpose |
| --- | --- | --- |
| `write_note` | `path`, `content` | Create or replace a Markdown note. |
| `append_note` | `path`, `text` | Append text, creating the note if needed. |
| `insert_under_heading` | `path`, `heading`, `text` | Insert text beneath a heading. |
| `replace_in_note` | `path`, `find`, `replace` | Replace the first matching literal string. |
| `set_frontmatter` | `path`, `key`, `value` | Set a frontmatter field. |
| `add_tag` | `path`, `tag` | Add a frontmatter tag. |
| `remove_tag` | `path`, `tag` | Remove a frontmatter tag. |
| `append_to_daily_note` | `text` | Append to or create today's root-level daily note. |
| `create_folder` | `path` | Create a vault-relative folder. |
| `move_note` | `from`, `to` | Move or rename a Markdown note. |
| `copy_note` | `from`, `to`, `overwrite?` | Copy a note without returning its body. |
| `copy_section` | `from`, `heading`, `to`, `under_heading?` | Copy a section into another note. |
| `move_section` | `from`, `heading`, `to`, `under_heading?` | Move a section into another note; creates a hidden `.bak` backup and reports its path. |
| `split_note` | `path`, `dest_folder?`, `level?` | Split a note into files at the selected heading level. |
| `delete_note` | `path` | Move a note to `.trash`; requires both write flags. |

### Other files

| Tool | Inputs | Purpose |
| --- | --- | --- |
| `create_file` | `path`, `content`, `encoding` | Create a non-Markdown file and return its direct path and Obsidian URI. |

`create_file` accepts `encoding="utf-8"` for text or `encoding="base64"` for
binary data. It refuses `.md` and `.markdown` extensions, existing destinations,
paths outside the vault, and the internal vault folders `.obsidian`, `.trash`,
`.git`, `.mcp-locks`, and `.mcp-open`. Parent folders are created as needed. Non-Markdown files remain in
the vault, but are not added to Markdown-only MCP searches or listings. The
result includes a URI of the form
`obsidian://open?path=<URL-encoded-absolute-path>`.

`move_section` first writes a hidden `.bak` copy of the source note and returns its
path in the result. The backup is non-Markdown, so it stays out of Markdown
listings and search. Use `read_note` to compare it with the result and
`delete_note` to remove it when satisfied; the server never deletes it
automatically.

## Development

```bash
python -m pip install '.[test]'
python -m pytest
```

The tests use temporary vault directories and do not modify a personal vault.

## History

See [`changelog.md`](changelog.md) for the Odysseus implementation history and
the new OpenCode MCP release.
