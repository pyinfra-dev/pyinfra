"""
Facts for information available through ``ubus`` queries on OpenWrt.
"""

from json import loads, JSONDecodeError
from typing_extensions import override
from typing import TypeAlias, Literal, TypedDict
from pyinfra.api import FactBase, ShortFactBase, FactProcessError
from pyinfra.api.command import QuoteString, StringCommand

JSON: TypeAlias = dict[str, "JSON"] | list["JSON"] | str | int | float | bool | None
DEFAULT_RESPONSE_CHARLIMIT = 5000


class UbusFact(FactBase[JSON]):
    """
    Returns a response to calling a ubus object.

    The response is in JSON, but the return value is the response serialized to a python object
    using the standard library json module.

    + path: path to the ubus object to call, e.g. "network.interface.lan"
    + procedure: name of the procedure to call on the object, e.g. "status"
    + json_argument: arguments to the called procedure as a JSON string, e.g. ``{"name": "eth0"}`` (optional)
    + set_response_charlimit: set the maximum number of characters allowed in the JSON response to prevent JSON decoder from using too many resources (default 5000, even when this arg is ``None``)
    """

    default = dict

    _charlimit = DEFAULT_RESPONSE_CHARLIMIT

    @override
    def requires_command(self, *args, **kwargs) -> Literal["ubus"]:
        return "ubus"

    @override
    def command(
        self,
        path: str,
        procedure: str,
        json_argument: str | None = None,
        set_response_charlimit: int | None = DEFAULT_RESPONSE_CHARLIMIT,
    ) -> StringCommand:
        if set_response_charlimit is not None:
            if not isinstance(set_response_charlimit, int):
                raise ValueError("set_response_charlimit must be an integer")
            if set_response_charlimit < 2:
                raise ValueError("set_response_charlimit is too small, must be at least 2")
            if set_response_charlimit:
                self._charlimit = set_response_charlimit
        bits: list[str | QuoteString] = ["ubus call"]
        bits.append(QuoteString(path))
        if procedure:
            bits.append(QuoteString(procedure))
        if json_argument:
            bits.append(QuoteString(json_argument))

        return StringCommand(*bits)

    @override
    def process(self, output: list[str]) -> JSON:
        json_response_string = "\n".join(output)
        if len(json_response_string) > self._charlimit:
            raise FactProcessError(
                "JSON response exceeded character limit, try increasing set_response_charlimit"
            )

        try:
            fact = loads(json_response_string)
        except JSONDecodeError as exc:
            raise FactProcessError("failed to decode JSON response") from exc

        return fact


class BoardResponseRelease(TypedDict):
    distribution: str
    version: str
    firmware_url: str
    revision: str
    target: str
    description: str
    builddate: str


class BoardResponse(TypedDict):
    kernel: str
    hostname: str
    system: str
    model: str
    board_name: str
    rootfs_type: str
    release: BoardResponseRelease


class Board(UbusFact):
    r"""Returns the output of ``ubus call system board`` as a python dictionary.

    + set_response_charlimit: set the maximum number of characters allowed in the JSON response to prevent JSON decoder from using too many resources (default 5000, even when this arg is ``None``)

    Example output:

    .. code:: python
        {
            "kernel": "4.9.128",
            "hostname": "OpenWrt",
            "system": "Qualcomm Atheros QCA956X ver 1 rev 0",
            "model": "TP-Link TL-WR1043N\/ND v4",
            "board_name": "tl-wr1043nd-v4",
            "rootfs_type": "squashfs",
            "release": {
                "distribution": "OpenWrt",
                "version": "18.06.5",
                "firmware_url": "https://downloads.openwrt.org/",
                "revision": "r7897-9d401013fc",
                "target": "ar71xx\/generic",
                "description": "OpenWrt 18.06.5 r7897-9d401013fc",
                "builddate": "1667849570"
                }
        }
    """

    @override
    def command(self, *args, set_response_charlimit: int | None = None, **kwargs) -> StringCommand:
        return super().command(
            path="system",
            procedure="board",
            json_argument=None,
            set_response_charlimit=set_response_charlimit,
        )


class Model(ShortFactBase[str]):
    """Returns the model name of the hardware running OpenWrt.

    The model is taken from the "model" key of the JSON returned by ``ubus call system board``.

    + set_response_charlimit: set the maximum number of characters allowed in the JSON response to prevent JSON decoder from using too many resources (default 5000, even when this arg is ``None``)
    """

    fact = Board

    @override
    def process_data(self, data: BoardResponse) -> str:
        try:
            model = data["model"]
        except KeyError as exc:
            raise FactProcessError("model is missing from JSON response") from exc
        if not isinstance(model, str):
            raise FactProcessError(
                "model should be a string, but it was not a string in the JSON response"
            )

        return model


class OpenWrtVersion(ShortFactBase[str]):
    """
    Returns the running version of OpenWrt.

    + set_response_charlimit: set the maximum number of characters allowed in the JSON response to prevent JSON decoder from using too many resources (default 5000, even when this arg is ``None``)
    """

    fact = Board

    @override
    def process_data(self, data: BoardResponse) -> str:
        # TypeError: TypedDict does not support instance and class checks
        # :(
        # if not isinstance(data, BoardResponse):
        #    raise FactProcessError(f"JSON response does not match schema in {__name__}.BoardResponse")

        if not isinstance(data, dict):
            raise FactProcessError("JSON response is not a JSON object")
        try:
            if not isinstance(data.get("release"), dict):
                raise FactProcessError('"release" key in JSON response is not a JSON object')
        except KeyError as exc:
            raise FactProcessError('"release" key missing from JSON response') from exc
        try:
            if not isinstance(version := data["release"]["version"], str):
                raise FactProcessError(
                    '"version" key in "release" JSON response object is not a JSON string'
                )
        except KeyError as exc:
            raise FactProcessError(
                '"version" key in key missing from JSON response object "release"'
            ) from exc
            version = data["release"]["version"]
        except KeyError as exc:
            raise FactProcessError("version is missing from JSON response") from exc
        if not isinstance(version, str):
            raise FactProcessError(
                "version should be a string, but it was not a string in the JSON response"
            )

        return version
