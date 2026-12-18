import pytest

from rco import __version__
from rco.cli import main


def test_version(capsys):
    with pytest.raises(SystemExit) as exc:
        main(["--version"])
    assert exc.value.code == 0
    assert capsys.readouterr().out.strip() == f"rco {__version__}"


def test_help(capsys):
    assert main([]) == 0
    assert "optimizer not implemented" in capsys.readouterr().out


def test_unimplemented_command_fails():
    with pytest.raises(SystemExit) as exc:
        main(["optimize"])
    assert exc.value.code != 0
