from typing import Literal

from mcp.server.fastmcp import FastMCP

from research_query import query
from rs import DEFAULT_ROOT, Registry

server = FastMCP("Research KB")

@server.tool()
def research_query(
    action: Literal["claim", "exp", "impact", "next", "startup", "audit", "search", "packet", "preflight"],
    id: str | None = None,
    text: str | None = None,
    section: str | None = None,
) -> dict:
    """Read experiments, audit citations, and search current research evidence."""
    request = {"action": action}
    request.update({key: value for key, value in (("id", id), ("text", text), ("section", section))
                    if value is not None})
    return query(Registry(DEFAULT_ROOT).load(), request)

if __name__ == "__main__":
    server.run(transport="stdio")
