"""Test the Main command."""

from pytest import CaptureFixture

from masterthermconnect.__main__ import main as MasterthermConnect


def test_help(capsys: CaptureFixture[str]) -> None:
    """Test the Main Help."""
    MasterthermConnect(["--help"])

    out, err = capsys.readouterr()
    assert out.startswith("usage: masterthermconnect [-h] [-v]")
    assert err == ""
