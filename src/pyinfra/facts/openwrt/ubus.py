"""
Facts for information available through ``ubus`` queries on OpenWrt.
"""

from json import loads, JSONDecodeError
from typing_extensions import override, TypeVar
from typing import TypeAlias, Literal, TypedDict
from pyinfra.api import FactBase, ShortFactBase, FactProcessError
from pyinfra.api.command import QuoteString, StringCommand

JSON: TypeAlias = dict[str, "JSON"] | list["JSON"] | str | int | float | bool | None
T = TypeVar("T")
DEFAULT_RESPONSE_CHARLIMIT = 5000

class UbusFactBase(FactBase[T]):
    """
    Returns a response to calling a ubus object.

    The response is in JSON, but the return value is the response serialized to a python object
    using the standard library json module.
    """

    abstract = True
    default = dict

    @override
    def requires_command(self, *args, **kwargs) -> Literal["ubus"]:
        return "ubus"

    @override
    def command(
        self,
        path: str,
        procedure: str,
        json_argument: str | None = None,
        response_charlimit: int = DEFAULT_RESPONSE_CHARLIMIT,
    ) -> StringCommand:
        """
        + path: path to the ubus object to call, e.g. "network.interface.lan"
        + procedure: name of the procedure to call on the object, e.g. "status"
        + json_argument: arguments to the called procedure as a JSON string, e.g. "{'name': 'eth0'}" (optional)
        + response_charlimit: maximum number of characters allowed in the JSON response to prevent JSON decoder from using too many resources
        """
        if not isinstance(response_charlimit, int):
            raise ValueError("response_charlimit must be an integer")
        if response_charlimit < 2:
            raise ValueError("response_charlimit is too small, must be at least 2")
        self._charlimit = response_charlimit
        bits: list[str | QuoteString] = ["ubus call"]
        bits.append(QuoteString(path))
        if procedure:
            bits.append(QuoteString(procedure))
        if json_argument:
            bits.append(QuoteString(json_argument))

        return StringCommand(*bits)

    @override
    def process(self, output: list[str]) -> T:
        json_response_string = "\n".join(output)
        if len(json_response_string) > self._charlimit:
            raise FactProcessError(
                "JSON response exceeded character limit, try increasing response_charlimit"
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


class Board(UbusFactBase[BoardResponse]):
    """
    Returns the output of ``ubus call system board`` as a python dictionary:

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
    def command(self, response_charlimit: int = DEFAULT_RESPONSE_CHARLIMIT):
        return super().command(
            path="system",
            procedure="board",
            json_argument=None,
            response_charlimit=response_charlimit,
        )


class Model(ShortFactBase[str]):
    """Returns the model name of the hardware running OpenWrt.

    The model is taken from the "model" key of the JSON returned by ``ubus call system board``.
    The JSON response character limit can be changed by specifying ``response_charlimit``.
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
    The JSON response character limit can be changed by specifying ``response_charlimit``.
    """

    fact = Board

    @override
    def process_data(self, data: BoardResponse):
        try:
            version = data["release"]["version"]
        except KeyError as exc:
            raise FactProcessError("version is missing from JSON response") from exc
        if not isinstance(version, str):
            raise FactProcessError(
                "version should be a string, but it was not a string in the JSON response"
            )

        return version
