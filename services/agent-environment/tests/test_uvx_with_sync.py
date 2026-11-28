"""
Guard for the extra requirements of UVX servers, such as "mcp<2".

Template is source of truth; install_mcp_packages.sh must stay in sync
(test_mcp_config_sync.py). That test reads package pins only. This one checks
that a `--with` requirement in a template entry is also on the matching
`uv tool install` line, so the install line requests the same packages the
template starts the server with. Servers installed from git have no install
line and are not covered.
"""

from __future__ import annotations

import json
import shlex
from pathlib import Path

AGENT_ENVIRONMENT = Path(__file__).parent.parent
TEMPLATE = AGENT_ENVIRONMENT / "src" / "agent_environment" / "mcp_server_template.json"
INSTALL_SCRIPT = AGENT_ENVIRONMENT / "dev_scripts" / "install_mcp_packages.sh"


def _package_and_with(args: list[str]) -> tuple[str | None, list[str]]:
    """Return the pinned package and the --with requirements of uv arguments.

    Accepts `--with=X`, `--with X` and `-w X`. The package is the first
    `name==version` among the `--from` value and the positional arguments.
    """
    requirements = []
    candidates = []
    args = list(args)
    while args:
        arg = args.pop(0)
        if arg in ("--with", "-w") and args:
            requirements.append(args.pop(0))
        elif arg.startswith("--with="):
            requirements.append(arg.split("=", 1)[1])
        elif arg == "--from" and args:
            candidates.append(args.pop(0))
        elif arg.startswith("--from="):
            candidates.append(arg.split("=", 1)[1])
        elif not arg.startswith("-"):
            candidates.append(arg)
    package = next((arg for arg in candidates if "==" in arg), None)
    return package, sorted(requirements)


def _with_requirements_from_template() -> dict[str, list[str]]:
    with open(TEMPLATE) as f:
        data = json.load(f)
    requirements = {}
    for server in data["mcpServers"].values():
        if server.get("command") != "uvx":
            continue
        package, with_requirements = _package_and_with(server.get("args", []))
        if package:
            requirements[package] = with_requirements
    return requirements


def _with_requirements_from_script() -> dict[str, list[str]]:
    requirements = {}
    script = INSTALL_SCRIPT.read_text().replace("\\\n", " ")
    for line in script.splitlines():
        if not line.strip().startswith("uv tool install"):
            continue
        args = shlex.split(line, comments=True)[3:]
        package, with_requirements = _package_and_with(args)
        if package:
            requirements[package] = with_requirements
    return requirements


def test_uvx_with_requirements_match_install_script():
    template = _with_requirements_from_template()
    script = _with_requirements_from_script()
    mismatches = [
        f"{package}: template {requirements}, install script {script[package]}"
        for package, requirements in sorted(template.items())
        if package in script and requirements != script[package]
    ]
    assert not mismatches, (
        "--with requirements differ between mcp_server_template.json and "
        "install_mcp_packages.sh:\n" + "\n".join(mismatches)
    )
