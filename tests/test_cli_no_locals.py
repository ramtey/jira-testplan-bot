"""A CLI crash never prints local variables.

Typer's default traceback shows each frame's locals. On n34's live check a
`testplan uat-gap` failure printed the whole loaded ``settings`` object; with
a configured .env that is the database URI and API keys in a terminal or log.
"""

from src.cli.main import app


def test_cli_tracebacks_hide_locals():
    assert app.pretty_exceptions_show_locals is False
