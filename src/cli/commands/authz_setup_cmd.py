"""authz-setup: fill in what ``testplan authz-check --preflight`` says is missing.

Local only: the login Keychain, the targets file and the protected-accounts
file. Nothing here touches the network. Tokens are read from a private file,
the clipboard, stdin or a hidden prompt, never argv, and are never printed.
"""

from __future__ import annotations

import sys
from pathlib import Path
from typing import Optional

import typer
from typing_extensions import Annotated

from ...app import authz_check as ac
from ...app import authz_setup as setup

authz_setup_app = typer.Typer(help="Set up n38 authz-check: Keychain tokens, object ids, protected identities (local only)",
                              no_args_is_help=True)

TargetsOpt = Annotated[Optional[str], typer.Option("--targets-file", help="Default: AUTHZ_TARGETS_FILE or ~/.config/jira-testplan-bot/authz_targets.yaml.")]
ProtectedOpt = Annotated[Optional[str], typer.Option("--protected-accounts-file", help="Default: the n35 protected-accounts file from settings.")]


def _fail(e: Exception) -> None:
    typer.echo(f"REFUSED: {ac.scrub(str(e))}")
    raise typer.Exit(2)


def _protected_path(explicit: Optional[str]) -> Path:
    from ...app import account_guard

    return Path(explicit).expanduser() if explicit else account_guard.config_path()


@authz_setup_app.command("token")
def token_cmd(
    account: Annotated[str, typer.Option("--account", help="a (the reader in another brokerage) or b (owns the objects).")],
    product: Annotated[Optional[str], typer.Option("--product", help="Only for a product with its own Keychain names in the targets file (e.g. pilot, digisign).")] = None,
    from_clipboard: Annotated[bool, typer.Option("--from-clipboard", help="Read the token from the clipboard, then empty the clipboard.")] = False,
    from_file: Annotated[Optional[str], typer.Option("--from-file", help="Read the token from this file: a regular file you own, mode 600 (or 400). Whitespace is stripped.")] = None,
    delete: Annotated[bool, typer.Option("--delete", help="With --from-file: overwrite and remove the file once the token is stored. A refused token leaves the file in place.")] = False,
    targets_file: TargetsOpt = None,
    protected_accounts_file: ProtectedOpt = None,
):
    """
    Store account A's or B's access token in the Keychain, after the same local
    checks a run makes. The token comes from a private file, the clipboard,
    stdin or a hidden prompt; it is never an argument and never printed.

    Refused: a token that is not a JWT, from a prod or unlisted issuer, expiring
    within 5 minutes, or belonging to a protected shared login.

    Stored with a WARNING: a token whose identity cannot be confirmed (a
    protected account lists no identities yet, or the token has no identity
    claim) or that is the same account as the other letter's slot.
    `testplan authz-check --go` refuses that slot, before any request, until
    the warning is fixed; --preflight --check-tokens lists it.

    Examples:
        testplan authz-setup token --account a --from-clipboard
        testplan authz-setup token --account a --product pilot --from-file ~/Downloads/pilot-a.txt --delete
        pbpaste | testplan authz-setup token --account b --product product-two
    """
    if from_file and from_clipboard:
        _fail(ac.Refused("use one of --from-file and --from-clipboard"))
    if delete and not from_file:
        _fail(ac.Refused("--delete only works with --from-file"))
    try:
        config = ac.load_targets(ac.targets_path(targets_file))
        protected = setup._load_protected(protected_accounts_file)
        if from_file:
            token = setup.read_token_file(Path(from_file))
        elif from_clipboard:
            token = setup.read_clipboard()
        elif not sys.stdin.isatty():
            token = sys.stdin.read()
        else:
            token = typer.prompt(f"Paste account {account.upper()}'s access token (hidden)", hide_input=True)
        facts = setup.store_token(config, which=account, product=product, token=token, protected=protected)
    except ac.Refused as e:
        if from_file and delete:
            typer.echo(f"Token file kept: {Path(from_file).expanduser()} (nothing stored).")
        _fail(e)
    token = ""
    typer.echo(f"Stored account {account.upper()} under {facts['service']} (used by {', '.join(facts['products'])}): "
               f"issuer {facts['issuer_host']}, expires in {facts['minutes_left']} min, identity #{facts['identity']}.")
    for w in facts.get("warnings") or []:
        typer.echo(f"WARNING: {ac.scrub(w)}")
    if facts.get("warnings"):
        typer.echo(f"WARNING: authz-check --go will refuse slot {facts['service']} until this is fixed.")
    if from_clipboard:
        typer.echo("Clipboard emptied.")
    if from_file and delete:
        try:
            setup.shred_file(Path(from_file))
        except ac.Refused as e:
            _fail(e)
        typer.echo(f"Token file overwritten and removed: {Path(from_file).expanduser()}")


@authz_setup_app.command("object")
def object_cmd(
    route_ids: Annotated[str, typer.Argument(help="Route id, or comma-separated ids that read the same object (testplan authz-check --preflight lists them).")],
    object_id: Annotated[str, typer.Argument(help="Id of an object account B owns, from B's own session.")],
    targets_file: TargetsOpt = None,
):
    """
    Set the b_object_id of one route, or of several that read the same object.
    Only that value changes; comments and layout stay, and a timestamped backup
    is kept beside the file.

    Examples:
        testplan authz-setup object product-one-record 123456
        testplan authz-setup object route-one,route-two 64f0c0ffee
    """
    path = ac.targets_path(targets_file)
    rids = [r.strip() for r in route_ids.split(",") if r.strip()]
    if not rids:
        _fail(ac.Refused("name at least one route id"))
    try:  # every id must exist before any is written
        known = {r.get("id") for r in ac.load_targets(path)["routes"] if isinstance(r, dict)}
    except ac.Refused as e:
        _fail(e)
    unknown = [r for r in rids if r not in known]
    if unknown:
        _fail(ac.Refused(f"no route {', '.join(unknown)} in {path}; known: {', '.join(sorted(map(str, known)))}"))
    for rid in rids:
        try:
            res = setup.set_object_id(path, rid, object_id)
        except ac.Refused as e:
            _fail(e)
        typer.echo(f"Route {res['route']}: object id set{' (was a placeholder)' if res['was_placeholder'] else ''}. "
                   f"Backup: {res['backup']}")


@authz_setup_app.command("identity")
def identity_cmd(
    alias: Annotated[str, typer.Argument(help="Protected account alias in the n35 protected-accounts file.")],
    identity: Annotated[str, typer.Argument(help="Its login email or Okta sub, as it appears in its tokens.")],
    protected_accounts_file: ProtectedOpt = None,
):
    """
    Add a login identity to a protected shared account, so authz-check can
    refuse that account's token. The n35 loader re-checks the file before it is
    written, and a timestamped backup is kept beside it.

    Example:
        testplan authz-setup identity shared-agent qa.agent@example.com
    """
    try:
        res = setup.add_identity(_protected_path(protected_accounts_file), alias, identity)
    except ac.Refused as e:
        _fail(e)
    if res["added"]:
        typer.echo(f"{res['alias']}: identity added ({res['identities']} now). Backup: {res['backup']}")
    else:
        typer.echo(f"{res['alias']}: already listed ({res['identities']} identities); nothing changed")
