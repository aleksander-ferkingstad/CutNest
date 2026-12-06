"""`cutnest-gui` console entry point: launch the Streamlit app.

Streamlit apps run under `streamlit run <script>`; this wrapper finds the
bundled `app.py` and hands off to Streamlit's CLI so users just type
`cutnest-gui` (optionally with a project path or `--online`).
"""

from __future__ import annotations

import sys
from pathlib import Path

from streamlit.web import cli as stcli


def main() -> None:
    app = Path(__file__).with_name("app.py")
    # "--" is Click's option/argument separator: it stops Streamlit's own CLI
    # from parsing the user's tokens (e.g. a project path) as its options, so
    # they arrive verbatim in the script's sys.argv[1:]. Lets users do
    # `cutnest-gui path/to/project.toml` to open and auto-save that file, or
    # `cutnest-gui --online` to use browser-based file handling.
    sys.argv = ["streamlit", "run", str(app), "--", *sys.argv[1:]]
    sys.exit(stcli.main())


if __name__ == "__main__":
    main()
