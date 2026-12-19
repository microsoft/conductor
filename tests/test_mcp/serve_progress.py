"""Progress checks shared by the invocation and lifecycle protocol tests."""

from mcp import Client, ProgressNotification
from mcp.client import IncomingMessage
from mcp.server.lowlevel import Server


async def check_progress_delivery(
    server: Server, name: str, arguments: dict[str, str | float]
) -> None:
    """A bounded wait must echo the caller's token and stay silent without one."""
    tokens: list[str | int] = []

    async def record(message: IncomingMessage) -> None:
        if isinstance(message, ProgressNotification):
            tokens.append(message.params.progress_token)

    async with Client(server, mode="legacy", message_handler=record) as client:
        result = await client.call_tool(name, arguments, meta={"progress_token": "tok-1"})
        assert not result.is_error, result
        assert tokens == ["tok-1"]

        tokens.clear()
        result = await client.call_tool(name, arguments)
        assert not result.is_error, result
        assert tokens == []
