"""Console entry point for the packaged codexctl shell script."""
import os
from pathlib import Path
import sys


def main():
    # This interpreter has websockets installed. Exec, so signals reach codexctl directly.
    os.environ.setdefault('CODEXCTL_PYTHON', sys.executable)
    script = str(Path(__file__).with_name('bin') / 'codexctl')
    os.execvp('bash', ['bash', script, *sys.argv[1:]])
