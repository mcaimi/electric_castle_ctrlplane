"""Command line entry point."""

from __future__ import annotations

import os
from pathlib import Path
from typing import Annotated

import typer
import uvicorn

from ec_ctrlplane.config import CONFIG_ENV_VAR, ConfigError, load_settings

app = typer.Typer(no_args_is_help=True, add_completion=False)


@app.callback()
def main() -> None:
    """Control plane for electric_castle vLLM managers."""


@app.command()
def serve(
    config: Annotated[
        Path | None, typer.Option("--config", "-c", help="Path to config.toml")
    ] = None,
    host: Annotated[str | None, typer.Option(help="Override server.host")] = None,
    port: Annotated[int | None, typer.Option(help="Override server.port")] = None,
    reload: Annotated[bool, typer.Option(help="Reload on code changes (development)")] = False,
) -> None:
    """Serve the backend proxy and the web UI."""
    try:
        settings = load_settings(config)
    except ConfigError as exc:
        typer.echo(f"error: {exc}", err=True)
        raise typer.Exit(code=2) from exc
    if config is not None:
        # The reloader re-imports the app factory in a subprocess; pass the path along.
        os.environ[CONFIG_ENV_VAR] = str(config.resolve())
    uvicorn.run(
        "ec_ctrlplane.asgi:create",
        factory=True,
        host=host or settings.server.host,
        port=port or settings.server.port,
        reload=reload,
        reload_dirs=[str(Path(__file__).parent)] if reload else None,
    )


@app.command("check-config")
def check_config(
    config: Annotated[
        Path | None, typer.Option("--config", "-c", help="Path to config.toml")
    ] = None,
) -> None:
    """Validate the config file and the API key of every backend and gateway."""
    try:
        settings = load_settings(config)
    except ConfigError as exc:
        typer.echo(f"error: {exc}", err=True)
        raise typer.Exit(code=2) from exc
    failed = False
    for upstream in [*settings.backends, *settings.gateways]:
        try:
            upstream.resolve_api_key()
            typer.echo(f"ok    {upstream.kind} {upstream.id}  {upstream.base_url}")
        except ConfigError as exc:
            failed = True
            typer.echo(f"error {exc}", err=True)
    if not settings.backends:
        typer.echo("warning: no backends configured", err=True)
    ui_dir = settings.server.ui_dir
    if ui_dir is None:
        typer.echo("warning: server.ui_dir not set, the web UI will not be served", err=True)
    elif not (ui_dir.expanduser() / "index.html").is_file():
        typer.echo(f"warning: no index.html in {ui_dir} (build the web UI first)", err=True)
    raise typer.Exit(code=1 if failed else 0)
