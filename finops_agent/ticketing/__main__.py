"""python -m finops_agent.ticketing resolve <proposal_id> --on YYYY-MM-DD [--wont-do]

For the stand-in ticketing system only: record that the change of a proposal was
carried out (or dropped), as a person closing the Jira ticket would. With real
Jira, the ticket's own resolution is read instead.
"""

from __future__ import annotations

import argparse
import sys
from datetime import date

from finops_agent.ticketing.factory import tickets_from_env
from finops_agent.ticketing.tracker import TicketTracker


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m finops_agent.ticketing")
    commands = parser.add_subparsers(dest="command", required=True)
    resolve = commands.add_parser("resolve")
    resolve.add_argument("proposal_id")
    resolve.add_argument("--on", type=date.fromisoformat, required=True)
    resolve.add_argument("--wont-do", action="store_true")
    options = parser.parse_args(argv)
    tickets = tickets_from_env()
    if not isinstance(tickets, TicketTracker):
        print("Resolve the ticket in Jira itself; this command is for the stand-in only.")
        return 2
    ticket = tickets.resolve(
        options.proposal_id, options.on.isoformat(), "Won't Do" if options.wont_do else "Done"
    )
    print(f"{ticket.key}: {ticket.status} on {ticket.resolved_on}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
