"""Fixtures any test may use."""
import pytest

from vigil.manager import Context


@pytest.fixture
def ctx(tmp_path):
    """A real Context (database, bus, folders) in a temporary directory, without any running part."""
    context = Context(tmp_path / "data", tmp_path / "models")
    yield context
    context.db.close()
