"""Version checks shared by both ends of the initialize handshake."""

from packaging.specifiers import SpecifierSet
from packaging.version import Version

from ..errors import InvalidRequest, UnsupportedSDKVersion


def check_sdk_version(version: object, supported: object) -> str:
    """Check the Runner's installed SDK package against the Host's range.

    Args:
        version: Runner's astrbot-sdk package version.
        supported: Nonempty PEP 440 range supported by the Host.

    Returns:
        The normalized package version.

    Raises:
        InvalidRequest: Either field is malformed.
        UnsupportedSDKVersion: The Host does not support this package version.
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
        raise UnsupportedSDKVersion(
            f"Runner uses astrbot-sdk {installed}, Host supports {supported}. "
            "Install a compatible astrbot-sdk in the Runner or upgrade AstrBot."
        )
    return str(installed)
