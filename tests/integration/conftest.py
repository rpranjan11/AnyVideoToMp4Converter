import pytest

from tests.fixtures.generate_fixtures import ensure_all, have_binaries


@pytest.fixture(scope="session")
def fixtures():
    if not have_binaries():
        pytest.skip("bin/ffmpeg + bin/ffprobe required for integration tests")
    return ensure_all()
