"""Utility functions for Wyoming protocol interactions to eliminate code duplication."""

from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
from typing import TYPE_CHECKING

from agent_cli.core.utils import print_error_message

if TYPE_CHECKING:
    import logging
    from collections.abc import AsyncGenerator

    from wyoming.client import AsyncClient


@asynccontextmanager
async def wyoming_client_context(
    server_ip: str,
    server_port: int,
    server_type: str,
    logger: logging.Logger,
    *,
    quiet: bool = False,
    connect_timeout: float | None = None,
) -> AsyncGenerator[AsyncClient, None]:
    """Context manager for Wyoming client connections with unified error handling.

    Args:
        server_ip: Wyoming server IP
        server_port: Wyoming server port
        server_type: Type of server (e.g., "ASR", "TTS", "wake word")
        logger: Logger instance
        quiet: If True, suppress console error messages
        connect_timeout: Limit for connecting; discard pending TCP writes on exit when set

    Yields:
        Connected Wyoming client

    Raises:
        ConnectionRefusedError: If connection fails
        Exception: For other connection errors

    """
    from wyoming.client import AsyncClient  # noqa: PLC0415

    uri = f"tcp://{server_ip}:{server_port}"
    logger.info("Connecting to Wyoming %s server at %s", server_type, uri)

    log_error = logger.debug if quiet and connect_timeout is not None else logger.error
    try:
        client = AsyncClient.from_uri(uri)
        try:
            async with asyncio.timeout(connect_timeout):
                await client.connect()
        except TimeoutError as exc:
            msg = f"Wyoming {server_type} timed out connecting."
            raise TimeoutError(msg) from exc
        logger.info("%s connection established", server_type)
        try:
            yield client
        finally:
            # Wyoming clears _writer before waiting for close, which can hang
            # flushing queued TCP data to a peer that has stopped reading.
            if (
                connect_timeout is not None
                and (writer := client._writer) is not None
                and writer.transport.get_write_buffer_size()
            ):
                writer.transport.abort()
            await client.disconnect()
    except ConnectionRefusedError:
        log_error("%s connection refused.", server_type, exc_info=True)
        if not quiet:
            print_error_message(
                f"{server_type} connection refused.",
                f"Is the Wyoming {server_type.lower()} server running at {uri}?",
            )
        raise
    except Exception as e:
        log_error("An error occurred during %s connection", server_type.lower(), exc_info=True)
        if not quiet:
            print_error_message(f"{server_type} error: {e}")
        raise
