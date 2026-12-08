"""Local stdio adapter for the Pult control API."""

import argparse
from functools import partial
from pathlib import Path
from mcp.server.fastmcp import FastMCP

from pult_control_client import configuration, execute, request


def server(send):
    mcp = FastMCP('pult-control')

    @mcp.tool()
    def participants() -> dict:
        """Read participants visible within the caller's Pult project scope."""
        return execute(send, {'action': 'participants'})

    @mcp.tool()
    def limits() -> dict:
        """Read the caller's current global quota observations."""
        return execute(send, {'action': 'limits'})

    @mcp.tool()
    def status(handoff_id: int | None = None, leader_id: int | None = None) -> dict:
        """Read visible orchestration runs, a single handoff, or a change of group lead."""
        return execute(send, {'action': 'status', 'handoff_id': handoff_id, 'leader_id': leader_id})

    @mcp.tool()
    def delegate(operation_id: str, from_run: int, to_executor: str, to_host: str, task_version: int,
                 target_task: str, target_version: int, file_id: int, sha256: str, reason: str) -> dict:
        """Request a scoped subtask transfer. Pult checks the current grant."""
        return execute(send, dict(locals(), action='delegate'))

    @mcp.tool()
    def handoff(operation_id: str, from_run: int, to_executor: str, to_host: str, task_version: int,
                file_id: int, sha256: str, reason: str) -> dict:
        """Request a whole-task transfer. Pult checks the current grant."""
        return execute(send, dict(locals(), action='handoff'))

    @mcp.tool()
    def accept_handoff(handoff_id: int, sha256: str) -> dict:
        """Accept a verified package with the intended receiver's own Pult identity."""
        return execute(send, {'action': 'accept', 'handoff_id': handoff_id, 'sha256': sha256})

    @mcp.tool()
    def leader(operation_id: str, from_run: int, task_version: int, to_executor: str, from_agent: str,
               to_agent: str, decision_sha: str, file_id: int, sha256: str) -> dict:
        """Request a change of lead within the existing group."""
        return execute(send, dict(locals(), action='leader'))

    @mcp.tool()
    def accept_leader(leader_id: int, sha256: str) -> dict:
        """Accept the lead role with the chosen participant's Pult identity."""
        return execute(send, {'action': 'accept_leader', 'leader_id': leader_id, 'sha256': sha256})

    return mcp


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--config', required=True, type=Path, help='private participant configuration')
    args = parser.parse_args()
    try:
        cfg = configuration(args.config, environment={})
    except (OSError, ValueError):
        parser.error('Pult MCP participant configuration could not be loaded.')
    server(partial(request, cfg, session='pult-mcp')).run(transport='stdio')


if __name__ == '__main__':
    main()
