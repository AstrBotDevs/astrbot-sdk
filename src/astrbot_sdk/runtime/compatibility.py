"""Version checks shared by both ends of the initialize handshake."""

import logging

from packaging.specifiers import SpecifierSet
from packaging.version import Version

from ..errors import InvalidRequest


def check_sdk_version(
    version: object,
    supported: object,
    *,
    source: str = "Host",
    logger: logging.Logger | None = None,
) -> str:
    """Validate version syntax and warn when the Runner is outside a declared range.

    Args:
        version: Runner's astrbot-sdk package version.
        supported: Nonempty PEP 440 range declared by the Host or plugin.
        source: Owner of the declared range, for diagnostics.
        logger: Destination for compatibility warnings.

    Returns:
        The normalized package version.

    Raises:
        InvalidRequest: Either field is malformed.
    """
    if not isinstance(version, str) or len(version) > 128:
        raise InvalidRequest("initialize requires sdk_version")
    try:
        installed = Version(version)
    except ValueError as exc:
        raise InvalidRequest("invalid sdk_version") from exc
    if not isinstance(supported, str):
        raise InvalidRequest("sdk_versions must be a PEP 440 range")
    try:
        versions = SpecifierSet(supported)
    except ValueError as exc:
        raise InvalidRequest("sdk_versions must be a PEP 440 range") from exc
    if not versions:
        raise InvalidRequest("sdk_versions must not be empty")
    if not versions.contains(installed, prereleases=True):
        (logger or logging.getLogger(__name__)).warning(
            "Runner uses astrbot-sdk %s outside the %s range %s. Continuing startup.",
            installed,
            source,
            versions,
        )
    return str(installed)
