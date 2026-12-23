"""Feature hook: exposes ``axon marketplace ...`` on the command line (see axon.features)."""
from __future__ import annotations


def _main(argv: list[str]) -> int:
    from axon.marketplace.cli import main       # loaded when it is used: every start of Axon reads this file
    return main(argv)


CLI_SUBCOMMANDS = {"marketplace": _main}
