"""Version checks shared by both ends of the initialize handshake."""

import re

from packaging.specifiers import SpecifierSet

from ..errors import InvalidRequest, UnsupportedSDKVersion

# Protocol v1 peers predating version advertisements implement only this API.
V1_BASELINE_API = "0.1"


def check_sdk_api(api: object, supported: object) -> str:
    """Validate the Runner's required Host API before loading a plugin.

    Args:
        api: Runner API level in major.minor form.
        supported: Nonempty PEP 440 range supported by the Host.

    Returns:
        The validated API level.

    Raises:
        InvalidRequest: Either field is malformed.
        UnsupportedSDKVersion: The Host cannot serve the Runner API.
    """
    if not isinstance(api, str) or not re.fullmatch(
        r"(0|[1-9][0-9]{0,8})\.(0|[1-9][0-9]{0,8})", api
    ):
        raise InvalidRequest("sdk_api_version must be a major.minor version")
    if not isinstance(supported, str):
        raise InvalidRequest("sdk_api_versions must be a PEP 440 range")
    try:
        versions = SpecifierSet(supported)
    except ValueError as exc:
        raise InvalidRequest("sdk_api_versions must be a PEP 440 range") from exc
    if not versions:
        raise InvalidRequest("sdk_api_versions must not be empty")
    if api not in versions:
        raise UnsupportedSDKVersion(
            f"Runner requires SDK API {api}, Host supports {supported}. "
            "Install a compatible astrbot-sdk in the Runner or upgrade AstrBot."
        )
    return api
