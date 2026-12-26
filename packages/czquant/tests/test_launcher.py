"""Exercise CLI dispatch without initializing a shared ledger or contacting venues."""

import shutil
import subprocess
import sys
from unittest.mock import Mock

import pytest
from czquant import cli, launcher


@pytest.fixture
def checkout(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    root = tmp_path / 'strategies'
    monkeypatch.setattr(launcher, 'STRATEGIES', root)
    for name in ('one', 'legacy', 'unlocked', '_template'):
        project = root / name
        project.mkdir(parents=True)
        (project / 'pyproject.toml').touch()
        if name != 'unlocked':
            (project / 'uv.lock').touch()
        if name != 'legacy':
            (project / 'runner.py').touch()
    (root / 'external').symlink_to(root / 'one', target_is_directory=True)
    (tmp_path / 'run config.yaml').write_text('strategy: {}')
    monkeypatch.setattr(cli, 'Store', Mock(side_effect=AssertionError('launcher opened the ledger')))
    return root


@pytest.mark.parametrize('override', [False, True])
def test_dispatch_to_strategy_environment(checkout, monkeypatch, override):
    monkeypatch.setattr(launcher.shutil, 'which', lambda name: f'/tools/{name}')
    monkeypatch.setenv('STRATEGY_RUNS_DIR', 'shared')
    monkeypatch.setenv('KALSHI_HISTORY_DIR', 'captures')
    monkeypatch.setenv('UV_PROJECT_ENVIRONMENT', 'outer-environment')
    monkeypatch.setenv('VIRTUAL_ENV', 'outer-environment')
    monkeypatch.setenv('UV_PROJECT', 'outer-project')
    execute = Mock(return_value=Mock(returncode=7))
    monkeypatch.setattr(launcher.subprocess, 'run', execute)
    options = ['--runs-dir', 'custom'] if override else []
    monkeypatch.setattr(sys, 'argv', ['czquant', *options, 'strategy', 'one', '--config', 'run config.yaml'])
    with pytest.raises(SystemExit) as exc:
        cli.main()
    assert exc.value.code == 7
    execute.assert_called_once()
    assert execute.call_args.args[0] == ['/tools/uv', 'run', '--locked', 'python', 'runner.py',
                                         '--config', str(checkout.parent / 'run config.yaml')]
    assert execute.call_args.kwargs['cwd'] == checkout / 'one'
    env = execute.call_args.kwargs['env']
    assert env['KALSHI_HISTORY_DIR'] == str(checkout.parent / 'captures')
    assert env['STRATEGY_RUNS_DIR'] == str(checkout.parent / ('custom' if override else 'shared'))
    assert {'VIRTUAL_ENV', 'UV_PROJECT', 'UV_PROJECT_ENVIRONMENT'}.isdisjoint(env)


def test_offline_runner_receives_config_in_its_own_environment(checkout, monkeypatch, capfd):
    project = checkout / 'one'
    (project / 'pyproject.toml').write_text('[project]\nname="one"\nversion="0.1"\nrequires-python=">=3.12"\n')
    (project / 'runner.py').write_text(
        'import sys\nfrom pathlib import Path\n'
        'assert Path(sys.prefix).resolve() == (Path.cwd() / ".venv").resolve()\n'
        'assert sys.argv[1] == "--config"\n'
        'print(Path(sys.argv[2]).read_text())\n'
    )
    monkeypatch.setenv('UV_OFFLINE', '1')
    monkeypatch.setenv('UV_CACHE_DIR', str(checkout.parent / 'cache'))
    monkeypatch.setenv('UV_PYTHON', sys.executable)
    monkeypatch.setenv('UV_PYTHON_DOWNLOADS', 'never')
    monkeypatch.delenv('UV_PROJECT', raising=False)
    uv = shutil.which('uv')
    assert uv
    (project / 'uv.lock').unlink()
    subprocess.run([uv, 'lock'], cwd=project, check=True)
    monkeypatch.setattr(sys, 'argv', ['czquant', 'strategy', 'one', '--config', 'run config.yaml'])
    with pytest.raises(SystemExit) as exc:
        cli.main()
    assert exc.value.code == 0
    assert capfd.readouterr().out.strip() == 'strategy: {}'


@pytest.mark.parametrize('name, config', [
    ('one', 'absent.yaml'), ('one', 'strategies'), ('unknown', 'run config.yaml'),
    ('../strategies/one', 'run config.yaml'), ('external', 'run config.yaml'),
    ('legacy', 'run config.yaml'), ('unlocked', 'run config.yaml'), ('_template', 'run config.yaml'),
])
def test_invalid_launch_fails_before_dispatch(checkout, monkeypatch, name, config):
    execute = Mock()
    monkeypatch.setattr(launcher.subprocess, 'run', execute)
    monkeypatch.setattr(sys, 'argv', ['czquant', 'strategy', name, '--config', config])
    with pytest.raises(SystemExit) as exc:
        cli.main()
    assert exc.value.code == 2
    execute.assert_not_called()
