"""A real MCP server over stdio exposing the read-only shop tools. Run by the MCP demo as a subprocess."""

from mcp.server.mcpserver import MCPServer

from agent_academy.world import Shop

server = MCPServer("toy-shop")
_shop = Shop()


@server.tool()
def get_order(order_id: str) -> dict:
    """Look up one order by its id, e.g. A100."""
    return _shop.get_order(order_id)


@server.tool()
def search_policy(query: str) -> dict:
    """Search the shop's policy documents."""
    return _shop.search_policy(query)


if __name__ == "__main__":
    server.run("stdio")
