"""CLI entry point for jlcpcb-cli."""

import json
import sys
from collections.abc import Sequence
from pathlib import Path
from typing import NoReturn

import click

from jlcpcb_cli.core.project_config import (
    DEFAULT_CONFIG,
    ProjectConfig,
    load_project_config,
)
from jlcpcb_cli.core.submit import Report, SubmitError, submit
from jlcpcb_cli.core.web_client import JlcpcbRefusedError, get_web_client
from jlcpcb_cli.core.billing import list_billing, get_billing_detail, get_billing_invoice
from jlcpcb_cli.core.orders import get_order
from jlcpcb_cli.core.parts import list_inventory
from jlcpcb_cli.core.smt import get_bom, get_usage
from jlcpcb_cli.core.web_orders import list_orders
from jlcpcb_cli.core.web_parts import list_parts_orders, get_parts_order
from jlcpcb_cli.core import auth

EXIT_BOM_PROBLEMS = 3


def _output(data) -> None:
    click.echo(json.dumps(data, indent=2, default=str))


@click.group()
@click.option("--json", "json_output", is_flag=True, hidden=True)
def cli(json_output):
    """JLCPCB order data CLI."""
    pass


@cli.command()
def login():
    """Login to JLCPCB via browser."""
    auth.login()


@cli.command("submit")
@click.option(
    "--config",
    "config_path",
    type=click.Path(exists=True, dir_okay=False, path_type=Path),
    default=DEFAULT_CONFIG,
    show_default=True,
    help="Project config to submit.",
)
def submit_order(config_path: Path) -> None:
    """Submit a board's PCB and PCBA order up to an assembly draft.

    Prints the report as JSON and the draft's URL; the order goes on from
    the draft in the browser. Exits 0 when the draft is ready, 3 when its
    BOM has problems and 1 on any other failure.
    """
    try:
        config = load_project_config(config_path)
    except Exception as e:
        _submit_failed(e)
    _warn(config.warnings)
    try:
        result = submit(get_web_client(), config, progress=_progress)
    except SubmitError as e:
        _output({**e.report, "step": e.step, "error": str(e.cause)})
        _warn(_run_warnings(e.report, config))
        _submit_failed(e)
    except Exception as e:
        _submit_failed(e)
    _output(result.report)
    _warn(_run_warnings(result.report, config))
    if result.ready:
        click.echo(f"Draft ready: {result.draft_url}", err=True)
        return
    noun = "problem" if result.bom_problems == 1 else "problems"
    click.echo(
        f"Stopped on {result.bom_problems} BOM {noun}, listed in the report. "
        f"Draft: {result.draft_url}",
        err=True,
    )
    sys.exit(EXIT_BOM_PROBLEMS)


def _progress(step: str) -> None:
    click.echo(step, err=True)


def _warn(warnings: Sequence[str]) -> None:
    for warning in warnings:
        click.echo(f"Warning: {warning}", err=True)


def _run_warnings(report: Report, config: ProjectConfig) -> list[str]:
    """The warnings the run added; the report starts with the config's."""
    return report["warnings"][len(config.warnings) :]


def _submit_failed(error: Exception) -> NoReturn:
    cause = error.cause if isinstance(error, SubmitError) else error
    message = f"Error: {error}"
    if isinstance(cause, JlcpcbRefusedError):
        message += (
            " Start the order again, in the browser or with submit, instead of "
            "finishing this draft."
            if isinstance(error, SubmitError) and error.lost
            else " Finish the submission in the browser instead of running submit "
            "again."
        )
    click.echo(message, err=True)
    sys.exit(1)


@cli.group()
def orders():
    """PCB/SMT order operations."""
    pass


@orders.command("list")
@click.option(
    "--status",
    type=click.Choice(["all", "shipped", "production", "cancelled", "unpaid", "review"]),
    default="all",
    help="Filter by order status.",
)
@click.option("--search", default=None, help="Search by keyword.")
@click.option("--limit", default=15, type=int, help="Results per page.")
@click.option("--page", default=1, type=int, help="Page number.")
def orders_list(status, search, limit, page):
    """List order batches."""
    try:
        result = list_orders(
            get_web_client(), status=status, search=search, limit=limit, page=page
        )
        _output(result)
    except Exception as e:
        click.echo(f"Error: {e}", err=True)
        sys.exit(1)


@orders.command("get")
@click.argument("batch_num")
def orders_get(batch_num):
    """Get full details for an order batch."""
    try:
        result = get_order(get_web_client(), batch_num)
        _output(result)
    except Exception as e:
        click.echo(f"Error: {e}", err=True)
        sys.exit(1)


@orders.command("bom")
@click.argument("batch_num")
def orders_bom(batch_num):
    """Get the per-component BOM of a batch's SMT orders."""
    try:
        result = get_bom(get_web_client(), batch_num)
        _output(result)
    except Exception as e:
        click.echo(f"Error: {e}", err=True)
        sys.exit(1)


@orders.command("usage")
@click.argument("batch_num")
def orders_usage(batch_num):
    """Get the Parts Manager stock a batch's SMT orders consumed."""
    try:
        result = get_usage(get_web_client(), batch_num)
        _output(result)
    except Exception as e:
        click.echo(f"Error: {e}", err=True)
        sys.exit(1)


@cli.group()
def parts():
    """Parts Manager: inventory and order history."""
    pass


@parts.command("inventory")
@click.option("--search", default="", help="Search by keyword.")
@click.option("--limit", default=30, type=int, help="Results per page.")
@click.option("--page", default=1, type=int, help="Page number.")
def parts_inventory(search, limit, page):
    """List components stored at JLCPCB."""
    try:
        result = list_inventory(
            get_web_client(), search=search, page=page, limit=limit
        )
        _output(result)
    except Exception as e:
        click.echo(f"Error: {e}", err=True)
        sys.exit(1)


@parts.command("list-orders")
@click.option(
    "--status",
    type=click.Choice(["all", "in_progress", "unpaid", "cancelled", "completed"]),
    default="all",
    help="Filter by order status.",
)
@click.option("--search", default=None, help="Search by keyword.")
@click.option("--limit", default=25, type=int, help="Results per page.")
@click.option("--page", default=1, type=int, help="Page number.")
def parts_list_orders(status, search, limit, page):
    """List parts purchase order batches."""
    try:
        result = list_parts_orders(
            get_web_client(), status=status, search=search, limit=limit, page=page
        )
        _output(result)
    except Exception as e:
        click.echo(f"Error: {e}", err=True)
        sys.exit(1)


@parts.command("get-order")
@click.argument("batch_no")
def parts_get_order(batch_no):
    """Get full details for a parts order batch."""
    try:
        result = get_parts_order(get_web_client(), batch_no)
        _output(result)
    except Exception as e:
        click.echo(f"Error: {e}", err=True)
        sys.exit(1)


@cli.group()
def billing():
    """Billing: payment history, receipts, and invoices."""
    pass


@billing.command("list")
@click.option("--search", default=None, help="Filter by batch number.")
@click.option("--limit", default=10, type=int, help="Results per page.")
@click.option("--page", default=1, type=int, help="Page number.")
def billing_list(search, limit, page):
    """List billing batch orders with payment summaries."""
    try:
        result = list_billing(
            get_web_client(), search=search, limit=limit, page=page
        )
        _output(result)
    except Exception as e:
        click.echo(f"Error: {e}", err=True)
        sys.exit(1)


@billing.command("get")
@click.argument("batch_num")
@click.option("--download", "download_dir", default=None, help="Save each receipt/credit note JSON to directory.")
def billing_get(batch_num, download_dir):
    """Get full billing detail with transaction receipts for a batch."""
    try:
        result = get_billing_detail(
            get_web_client(), batch_num, download_dir=download_dir
        )
        _output(result)
    except Exception as e:
        click.echo(f"Error: {e}", err=True)
        sys.exit(1)


@billing.command("invoice")
@click.argument("batch_num")
@click.option("--download", "download_dir", default=None, help="Save invoice JSON to directory.")
def billing_invoice(batch_num, download_dir):
    """Get invoice data for a billing batch."""
    try:
        result = get_billing_invoice(
            get_web_client(), batch_num, download_dir=download_dir
        )
        _output(result)
    except Exception as e:
        click.echo(f"Error: {e}", err=True)
        sys.exit(1)


def main():
    cli()
