from pathlib import Path


DIRECTORY_PREFIX = "nslaunch-portal-"
APP_ID_PREFIX = "io.smind.Nslaunch.Portal.p"
SOCKET = "portal.sock"
HOST_PORTAL_SOCKET = "NSLAUNCH_PORTAL_SOCKET"
HOST_DOCUMENT_VIEW = "NSLAUNCH_PORTAL_DOCUMENT_VIEW"


def guest_documents(uid: int) -> Path:
    return Path("/run/user") / str(uid) / "doc"
