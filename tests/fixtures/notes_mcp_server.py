"""A tiny MCP server used by tests/test_mcp_host.py: keeps notes in memory."""
from mcp.server.mcpserver import MCPServer
from mcp_types import ToolAnnotations

server = MCPServer("notes")
NOTES = ["buy milk"]


@server.tool(description="List all notes.", annotations=ToolAnnotations(read_only_hint=True))
def list_notes() -> str:
    return "\n".join(NOTES)


@server.tool(description="Add a note.", annotations=ToolAnnotations(read_only_hint=False, destructive_hint=False))
def add_note(text: str, pinned: bool = False) -> str:
    NOTES.append(text)
    return f"Added note {len(NOTES)}: {text}{' (pinned)' if pinned else ''}"


@server.tool(description="Search notes for a word.")
def search_notes(word: str) -> str:
    return "\n".join(n for n in NOTES if word in n) or "no matches"


@server.tool(description="Always fails.")
def broken() -> str:
    raise RuntimeError("the notebook is on fire")


if __name__ == "__main__":
    server.run()
