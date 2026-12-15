from ninja.errors import HttpError

from sessions.admission import AdmissionError, RepoAccessError


def admission_refusal(err: AdmissionError) -> tuple[int, dict]:
    """``err`` as an API answer: a 400 with its message, or an opaque 404 for a repository the caller may not run on,
    so its existence is not confirmed."""
    if isinstance(err, RepoAccessError):
        raise HttpError(404, str(err)) from err
    return 400, {"detail": str(err)}
