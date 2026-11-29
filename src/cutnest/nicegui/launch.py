"""Launch the opt-in NiceGUI desktop preview."""

from __future__ import annotations

import argparse
import secrets
from pathlib import Path


def main() -> None:
    parser = argparse.ArgumentParser(description="Launch the experimental CutNest desktop GUI.")
    parser.add_argument("project", nargs="?", type=Path, help="project TOML file to open")
    parser.add_argument(
        "--browser", action="store_true", help="open the preview in a browser instead of a window"
    )
    args = parser.parse_args()
    try:
        from nicegui import app, ui
        from nicegui.native.native_mode import find_open_port
        from tomlkit.exceptions import TOMLKitError

        from cutnest.loader import ProjectError
        from cutnest.nicegui.access import LocalAccess
        from cutnest.nicegui.app import create_page
        from cutnest.nicegui.document import ProjectDocument
        from cutnest.nicegui.recovery import RecoveryStore, recovery_dir
    except ModuleNotFoundError as error:
        if error.name not in {"nicegui", "tomlkit", "webview"}:
            raise
        parser.exit(2, "Install the NiceGUI extra with: pip install 'cutnest[nicegui]'\n")
    if args.project:
        # Fail before starting the server instead of loading a partial project.
        try:
            ProjectDocument.open(args.project)
        except (OSError, UnicodeError, TOMLKitError, ProjectError) as error:
            parser.exit(2, f"Could not open project: {error}\n")
    token = secrets.token_hex(24)
    port = find_open_port()
    app.add_middleware(LocalAccess, token=token, port=port)

    @ui.page("/")
    def index() -> None:
        create_page(args.project, desktop=not args.browser, recovery=RecoveryStore(recovery_dir()))

    url = f"http://127.0.0.1:{port}/?token={token}"
    if args.browser:
        print(f"CutNest preview: {url}", flush=True)
    else:
        app.native.window_args.update(url=url, confirm_close=True)
    ui.run(
        host="127.0.0.1",
        port=port,
        title="CutNest — NiceGUI preview",
        native=not args.browser,
        show=False,
        window_size=None if args.browser else (1280, 800),
        reload=False,
        show_welcome_message=False,
    )
