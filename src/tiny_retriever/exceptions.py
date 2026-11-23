"""Customized exceptions."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from collections.abc import Generator, Sequence


class ServiceError(Exception):
    """Exception raised when the requested data is not available on the server.

    Parameters
    ----------
    err : str
        Service error message.
    url : str
        The requested URL. Also available as the ``url`` attribute.
    status : int, optional
        HTTP status of the response, or ``None`` (default) when the
        request failed without one. Also available as the ``status``
        attribute.
    """

    def __init__(self, err: str, url: str, status: int | None = None) -> None:
        self._err = err
        self.url = url
        self.status = status
        self.message = "Service returned the following error message:\n"
        self.message += f"URL: {url}\nERROR: {err}\n"
        super().__init__(self.message)

    def __reduce__(self) -> tuple[type[ServiceError], tuple[str, str, int | None], dict[str, Any]]:
        # args holds only the formatted message, so rebuild from the constructor arguments.
        return type(self), (self._err, self.url, self.status), self.__dict__


class InputValueError(Exception):
    """Exception raised for invalid input.

    Parameters
    ----------
    inp : str
        Name of the input parameter
    valid_inputs : tuple
        List of valid inputs
    given : str, optional
        The given input, defaults to None.
    """

    def __init__(
        self,
        inp: str,
        valid_inputs: Sequence[str | int] | Generator[str | int, None, None],
    ) -> None:
        self.message = f"Given {inp} is invalid. Valid options are:\n"
        self.message += "\n".join(str(i) for i in valid_inputs)
        super().__init__(self.message)


class InputTypeError(Exception):
    """Exception raised when a function argument type is invalid.

    Parameters
    ----------
    arg : str
        Name of the function argument
    valid_type : str
        The valid type of the argument
    example : str, optional
        An example of a valid form of the argument, defaults to None.
    """

    def __init__(self, arg: str, valid_type: str) -> None:
        self.message = f"The {arg} argument should be of type {valid_type}"
        super().__init__(self.message)
