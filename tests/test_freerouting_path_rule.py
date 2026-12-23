"""A tool call cannot choose which file the server runs as the router."""

import commands.freerouting as fr
import pytest

pytestmark = [pytest.mark.unit, pytest.mark.router_path_rule]


@pytest.fixture
def setup(tmp_path, monkeypatch):
    jar = tmp_path / "configured.jar"
    jar.write_bytes(b"PK\x03\x04")
    monkeypatch.setattr(fr, "DEFAULT_FREEROUTING_JAR", str(jar))
    monkeypatch.setattr(fr, "_find_native_router", lambda: None)
    return tmp_path, jar


def test_other_jar_program_or_missing_file_is_refused(setup):
    folder, _ = setup
    other = folder / "other.jar"
    other.write_bytes(b"PK\x03\x04")
    for path in (str(other), "/bin/sh", str(folder / "missing.jar")):
        with pytest.raises(ValueError, match="not a configured Freerouting"):
            fr._choose_router(path)


def test_configured_jar_is_accepted_directly_and_through_a_link(setup):
    folder, jar = setup
    link = folder / "link.jar"
    link.symlink_to(jar)
    assert fr._choose_router(str(jar)) == str(jar)
    assert fr._choose_router(str(link)) == str(link)
    assert fr._choose_router(None) == str(jar)
