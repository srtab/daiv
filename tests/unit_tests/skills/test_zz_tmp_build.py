import io
import zipfile
from unittest.mock import patch


def test_tmp_build_is_stable_across_the_clock(build_skill_zip):
    import time

    a = build_skill_zip(extra_files={"a.md": b"x"})
    t = time.time()
    # The clock moves 63 seconds between the builds, crossing a minute boundary.
    with patch("time.time", lambda: t + 63), patch("time.localtime", side_effect=lambda s=None: time.localtime(t + 63)[:6]):
        b = build_skill_zip(extra_files={"a.md": b"x"})
    assert a == b
    archive = zipfile.ZipFile(io.BytesIO(a))
    assert all(info.date_time == (1980, 1, 1, 0, 0, 0) for info in archive.infolist())
    assert all(info.compress_type == zipfile.ZIP_DEFLATED for info in archive.infolist())
    assert archive.testzip() is None
