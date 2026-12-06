"""Run a native file picker in a separate process from Streamlit."""

from __future__ import annotations

import json
import sys
import tkinter as tk
from tkinter import filedialog


def main() -> None:
    root = tk.Tk()
    root.withdraw()
    try:
        root.attributes("-topmost", True)
        path = filedialog.askopenfilename(
            parent=root,
            title="Open CutNest project",
            initialdir=sys.argv[1],
            filetypes=[("TOML projects", "*.toml")],
        )
        print(json.dumps(path))
    finally:
        root.destroy()


if __name__ == "__main__":
    main()
