"""Rich console UI: transcript, cart and state."""

from __future__ import annotations

from rich.console import Console
from rich.panel import Panel
from rich.table import Table

from app.state import CallContext


class ConsoleUI:
    def __init__(self, currency: str = "PKR") -> None:
        """Create the Rich console used for all screen output."""
        self.console = Console(highlight=False)
        self.currency = currency

    def banner(self, title: str, subtitle: str = "") -> None:
        """Show the title box at startup."""
        self.console.print(Panel.fit(f"[bold]{title}[/]\n{subtitle}", border_style="cyan"))

    def info(self, msg: str) -> None:
        """Print a grey info message."""
        self.console.print(f"[dim]{msg}[/]")

    def warn(self, msg: str) -> None:
        """Print a yellow warning."""
        self.console.print(f"[bold yellow]⚠ {msg}[/]")

    def error(self, msg: str) -> None:
        """Print a red error."""
        self.console.print(f"[bold red]✖ {msg}[/]")

    def agent(self, text: str) -> None:
        """Print what the agent (Sara) says."""
        self.console.print(f"[bold cyan]Sara:[/] {text}")

    def customer(self, text: str) -> None:
        """Print what the caller said."""
        self.console.print(f"[bold green]Caller:[/] {text}")

    def listening(self) -> None:
        """Show 'listening...' while waiting for the caller."""
        self.console.print("[dim]🎤 listening…[/]", end="\r")

    def tool(self, name: str) -> None:
        """Show which tool the AI is using."""
        self.console.print(f"[dim]  ↳ tool: {name}[/]")

    def status(self, ctx: CallContext) -> None:
        """Show the current step, cart table, customer details and saved orders."""
        t = Table(show_header=True, header_style="bold magenta", box=None, padding=(0, 1))
        t.add_column("Item")
        t.add_column("Qty", justify="right")
        t.add_column("Price", justify="right")
        t.add_column("Line", justify="right")
        for l in ctx.cart.lines.values():
            t.add_row(l.name, str(l.quantity), f"{l.unit_price:g}", f"{l.line_total:g}")
        if ctx.cart.lines:
            t.add_row("[bold]Total[/]", "", "", f"[bold]{ctx.cart.total:g} {self.currency}[/]")
        details = f"Name: {ctx.customer_name or '-'}   Phone: {ctx.phone or '-'}"
        orders = f"   Orders: {', '.join(ctx.order_ids)}" if ctx.order_ids else ""
        body = t if ctx.cart.lines else "[dim]cart empty[/]"
        self.console.print(
            Panel(body, title=f"[bold]{ctx.state.value}[/]", subtitle=details + orders, border_style="magenta")
        )
