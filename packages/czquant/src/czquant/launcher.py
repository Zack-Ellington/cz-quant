"""Launch a configured strategy from this checkout in its own locked uv project."""

import os
import shutil
import subprocess
from pathlib import Path

STRATEGIES = Path(__file__).resolve().parents[4] / 'strategies'


def discover() -> dict[str, Path]:
    """Return the checkout's configured strategies by directory name."""
    return {
        runner.parent.name: runner.parent
        for runner in STRATEGIES.glob('*/runner.py')
        if not runner.parent.name.startswith(('_', '.'))
        and runner.is_file() and not runner.is_symlink() and not runner.parent.is_symlink()
        and (runner.parent / 'pyproject.toml').is_file()
        and (runner.parent / 'uv.lock').is_file()
    }


def run(project: Path, config: Path, runs_dir: str | None) -> int:
    """Run the selected project and return its exit status, preserving caller-relative paths."""
    config = config.expanduser().resolve()
    if not config.is_file():
        raise ValueError(f'expected a configuration file at {config}')
    uv = shutil.which('uv')
    if not uv:
        raise ValueError('uv is required to launch strategies')
    env = os.environ.copy()
    for key in ('VIRTUAL_ENV', 'UV_PROJECT', 'UV_PROJECT_ENVIRONMENT'):
        env.pop(key, None)
    root = runs_dir or env.get('STRATEGY_RUNS_DIR')
    if root:
        env['STRATEGY_RUNS_DIR'] = str(Path(root).expanduser().resolve())
    if history := env.get('KALSHI_HISTORY_DIR', '').strip():
        env['KALSHI_HISTORY_DIR'] = str(Path(history).expanduser().resolve())
    command = [uv, 'run', '--locked', 'python', 'runner.py', '--config', str(config)]
    return subprocess.run(command, cwd=project, env=env, check=False).returncode
