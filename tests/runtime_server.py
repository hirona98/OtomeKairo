import os
import subprocess
import sys
from pathlib import Path


def launch_server(root: Path, port: int) -> subprocess.CompletedProcess:
    return subprocess.run(
        [sys.executable, "-m", "otomekairo.run"],
        cwd=root.parent,
        env={
            **os.environ,
            "PYTHONPATH": str(Path(__file__).resolve().parents[1] / "src"),
            "OTOMEKAIRO_HOST": "127.0.0.1",
            "OTOMEKAIRO_PORT": str(port),
            "OTOMEKAIRO_DATA_DIR": str(root),
            "OTOMEKAIRO_SHUTDOWN_ON_STDIN_EOF": "1",
        },
        input="", capture_output=True, text=True, timeout=30,
    )
