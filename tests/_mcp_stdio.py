from pathlib import Path
import sys

from mcp import StdioServerParameters


REPOSITORY_ROOT = Path(__file__).resolve().parents[1]


def stdio_server_parameters(cwd, *args):
    return StdioServerParameters(
        command=sys.executable,
        cwd=str(cwd),
        args=["-B", "-m", "pv_topology.interfaces.mcp_server", *args],
        env={"PYTHONPATH": str(REPOSITORY_ROOT)},
    )
