"""Jira Client module.

This module implements a friendly (well, friendlier) interface between the raw JSON
responses from Jira and the Resource/dict abstractions provided by this library. Users
will construct a JIRA object as described below. Full API documentation can be found
at: https://jira.readthedocs.io/en/latest/.
"""

from __future__ import annotations

import calendar
import copy
import datetime
import hashlib
import inspect
import json
import logging as _logging
import os
import re
import sys
import threading
import time
import types
import urllib
import warnings
from collections import OrderedDict
from collections.abc import Iterable, Iterator, Sequence
from functools import cache, wraps
from io import BufferedReader, BytesIO
from numbers import Number
from typing import (
    Any,
    BinaryIO,
    Callable,
    Generic,
    Literal,
    NamedTuple,
    ParamSpec,
    SupportsIndex,
    TypeVar,
    Union,
    cast,
    get_args,
    get_origin,
    get_type_hints,
    no_type_check,
    overload,
)
from urllib.parse import parse_qs, quote, urlparse

import requests
from packaging.version import parse as parse_version
from requests import Response
from requests.auth import AuthBase
from requests.cookies import RequestsCookieJar
from requests.structures import CaseInsensitiveDict
from requests.utils import get_netrc_auth
from requests_toolbelt import MultipartEncoder

from jira import __version__
from jira.exceptions import JIRAError, NotJIRAInstanceError
from jira.resilientsession import PrepareRequestForRetry, ResilientSession
from jira.resources import (
    AgileResource,
    Attachment,
    Board,
    Comment,
    CommentProperty,
    Component,
    Customer,
    CustomFieldOption,
    Dashboard,
    DashboardGadget,
    DashboardItemProperty,
    DashboardItemPropertyKey,
    Field,
    Filter,
    Group,
    Issue,
    IssueLink,
    IssueLinkType,
    IssueProperty,
    IssueSecurityLevelScheme,
    IssueType,
    IssueTypeScheme,
    NotificationScheme,
    PermissionScheme,
    PinnedComment,
    Priority,
    PriorityScheme,
    Project,
    RemoteLink,
    RequestType,
    Resolution,
    Resource,
    Role,
    SecurityLevel,
    ServiceDesk,
    Sprint,
    Status,
    StatusCategory,
    User,
    Version,
    Votes,
    Watchers,
    WorkflowScheme,
    Worklog,
)
from jira.utils import json_loads, remove_empty_attributes, threaded_requests

try:
    from requests_jwt import JWTAuth
except ImportError:
    pass


LOG = _logging.getLogger("jira")
LOG.addHandler(_logging.NullHandler())

# Jira Cloud account ids are either a 24 character hex string or a "<prefix>:<uuid>"
# pair, e.g. "5b10ac8d82e05b22cc7d4ef5" or "712020:c3eb69e6-897e-4578-a9f5-8d42fd5e948d".
CLOUD_ACCOUNT_ID_RE = re.compile(
    r"^(?:[0-9a-f]{24}|[0-9a-z]+:[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})$",
    re.IGNORECASE,
)


P = ParamSpec("P")
R = TypeVar("R")


def cloud_api(client_method: Callable[P, R]) -> Callable[P, R | None]:
    """A convenience decorator to check if the Jira instance is cloud.

    Checks if the client instance is talking to Cloud Jira. If it is, return
    the result of the called client method. If not, return None and log a
    warning.

    Args:
      client_method: The method that is being called by the client.

    Returns:
      Either the result of the wrapped function or None.

    Raises:
      JIRAError: In the case the error is not an HTTP error with a status code.
      NotJIRAInstanceError: In the case that the first argument to this method
       is not a `client.JIRA` instance.
    """

    @wraps(client_method)
    def check_if_cloud(*args: P.args, **kwargs: P.kwargs) -> R | None:
        # The first argument of any class instance is a `self`
        # reference. Avoiding magic numbers here.
        instance = next(arg for arg in args)
        if not isinstance(instance, JIRA):
            raise NotJIRAInstanceError(instance)

        if instance._is_cloud:
            return client_method(*args, **kwargs)

        instance.log.warning(
            "This functionality is not available on Jira Data Center (Server) version."
        )
        return None

    return check_if_cloud


def experimental_atlassian_api(
    client_method: Callable[P, R],
) -> Callable[P, R | None]:
    """A convenience decorator to inform if a client method is experimental.

    Indicates the path covered by the client method is experimental. If the path
    disappears or the method becomes disallowed, this logs an error and returns
    None. If another kind of exception is raised, this re-raises.

    Raises:
      JIRAError: In the case the error is not an HTTP error with a status code.
      NotJIRAInstanceError: In the case that the first argument to this method is
       is not a `client.JIRA` instance.

    Returns:
      Either the result of the wrapped function or None.
    """

    @wraps(client_method)
    def is_experimental(*args: P.args, **kwargs: P.kwargs) -> R | None:
        instance = next(arg for arg in args)
        if not isinstance(instance, JIRA):
            raise NotJIRAInstanceError(instance)

        try:
            return client_method(*args, **kwargs)
        except JIRAError as e:
            response = getattr(e, "response", None)
            if response is not None and response.status_code in [405, 404]:
                instance.log.warning(
                    f"Functionality at path {response.url} is/was experimental. "
                    f"Status Code: {response.status_code}"
                )
                return None
            else:
                raise

    return is_experimental


def _resource_classes(annotation: Any) -> tuple[type[Resource], ...]:
    """Resource subclasses an annotation admits, looking inside unions and Optional."""
    if get_origin(annotation) in (Union, types.UnionType):
        return tuple(c for a in get_args(annotation) for c in _resource_classes(a))
    if (
        get_origin(annotation) is None
        and isinstance(annotation, type)
        and issubclass(annotation, Resource)
    ):
        return (annotation,)
    return ()


def _accepted_resource_classes(func: Callable) -> dict[str, tuple[type[Resource], ...]]:
    try:
        hints = get_type_hints(func)
    except Exception:
        return {}
    return {name: _resource_classes(hint) for name, hint in hints.items()}


def translate_resource_args(func: Callable[P, R]) -> Callable[P, R]:
    """Decorator that converts Issue and Project arguments to their key, and IssueLinkType to its name.

    An argument, positional or keyword, is passed through unchanged when the
    annotation of the parameter it binds to accepts its class. Arguments that
    land in ``**kwargs`` are never converted. If the annotations cannot be
    resolved, every Issue, Project and IssueLinkType argument is converted.

    Args:
        func (Callable): the function to decorate
    """
    parameters = inspect.signature(func).parameters.values()
    positional_names = [
        p.name
        for p in parameters
        if p.kind in (p.POSITIONAL_ONLY, p.POSITIONAL_OR_KEYWORD)
    ]
    var_positional_name = next(
        (p.name for p in parameters if p.kind is p.VAR_POSITIONAL), None
    )
    keyword_names = {
        p.name
        for p in parameters
        if p.kind in (p.POSITIONAL_OR_KEYWORD, p.KEYWORD_ONLY)
    }
    # Resolved on first call: while the class body runs, names defined later in
    # the module, JIRA among them, are not bound yet.
    accepted: dict[str, tuple[type[Resource], ...]] | None = None
    # The converted arguments no longer match P.
    call_with_keys: Callable[..., R] = func

    def translate(arg: Any, param: str | None) -> Any:
        assert accepted is not None
        if not isinstance(arg, Issue | Project | IssueLinkType):
            return arg
        if param is not None and isinstance(arg, accepted.get(param, ())):
            return arg
        return arg.name if isinstance(arg, IssueLinkType) else arg.key

    @wraps(func)
    def wrapper(*args: Any, **kwargs: Any) -> Any:
        nonlocal accepted
        if accepted is None:
            accepted = _accepted_resource_classes(func)
        new_args = [
            translate(
                arg,
                positional_names[i]
                if i < len(positional_names)
                else var_positional_name,
            )
            for i, arg in enumerate(args)
        ]
        new_kwargs = {
            name: translate(value, name) if name in keyword_names else value
            for name, value in kwargs.items()
        }
        return call_with_keys(*new_args, **new_kwargs)

    return cast("Callable[P, R]", wrapper)


def _field_worker(
    fields: dict[str, Any] | None = None, **fieldargs: Any
) -> dict[str, dict[str, Any]] | dict[str, dict[str, str]]:
    if fields is not None:
        return {"fields": fields}
    return {"fields": fieldargs}


ResourceType = TypeVar("ResourceType", bound=Resource)


class ResultList(list[ResourceType], Generic[ResourceType]):
    def __init__(
        self,
        iterable: Iterable[ResourceType] | None = None,
        _startAt: int = 0,
        _maxResults: int = 0,
        _total: int | None = None,
        _isLast: bool | None = None,
        _nextPageToken: str | None = None,
    ) -> None:
        """Results List.

        Args:
            iterable (Iterable): [description]. Defaults to None.
            _startAt (int): Start page. Defaults to 0.
            _maxResults (int): Max results per page. Defaults to 0.
            _total (Optional[int]): Total results from query. Defaults to 0.
            _isLast (Optional[bool]): True to mark this page is the last page? (Default: ``None``).
            _nextPageToken (Optional[str]): Token for fetching the next page of results. Defaults to None.
             see `The official API docs <https://developer.atlassian.com/cloud/jira/platform/rest/v3/intro/#expansion:~:text=for%20all%20operations.-,isLast,-indicates%20whether%20the>`_
        """
        if iterable is not None:
            list.__init__(self, iterable)
        else:
            list.__init__(self)

        self.startAt = _startAt
        self.maxResults = _maxResults
        # Optional parameters:
        self.isLast = _isLast
        self.total = _total if _total is not None else len(self)

        self.iterable: list[ResourceType] = list(iterable) if iterable else []
        self.current = self.startAt
        self.nextPageToken = _nextPageToken

    def __next__(self) -> ResourceType:
        self.current += 1
        if self.current > self.total:
            raise StopIteration
        else:
            return self.iterable[self.current - 1]

    def __iter__(self) -> Iterator[ResourceType]:
        return super().__iter__()

    # fmt: off
    @overload
    def __getitem__(self, i: SupportsIndex) -> ResourceType: ...  # noqa: E704
    @overload
    def __getitem__(self, s: slice) -> list[ResourceType]: ...  # noqa: E704
    def __getitem__(self, slice_or_index: SupportsIndex | slice) -> ResourceType | list[ResourceType]: # noqa: E301,E261
        return list.__getitem__(self, slice_or_index)
    # fmt: on


class _OffsetPaging(NamedTuple):
    """Paging fields of a ``startAt`` response, defaulted the way ``ResultList`` reports them."""

    start_at: int
    max_results: int
    total: int | None
    is_last: bool
    # The response's own ``maxResults``; None when it sent none.
    server_page_size: int | None

    @classmethod
    def of(cls, resource: Any) -> _OffsetPaging:
        if not isinstance(resource, dict):
            return cls(
                start_at=0, max_results=1, total=1, is_last=True, server_page_size=None
            )
        total = resource.get("total")
        return cls(
            start_at=resource.get("startAt", 0),
            max_results=resource.get("maxResults", 1),
            total=int(total) if total is not None else None,
            # 'isLast' is an optional key added in Jira Agile 6.7.6; the core API omits it.
            is_last=resource.get("isLast", False),
            server_page_size=resource.get("maxResults"),
        )


def _page_params(
    params: dict[str, Any] | None, start_at: int | None, max_results: int | None
) -> dict[str, Any]:
    """Build the params for one ``startAt`` request.

    Every request gets a fresh JSON round-tripped copy of ``params``, so nothing
    holding an earlier request's params (a mock recording calls, say) sees it change.
    """
    page_params: dict[str, Any] = json.loads(json.dumps(params)) if params else {}
    if start_at is not None:
        page_params["startAt"] = start_at
    if max_results is not None:
        page_params["maxResults"] = max_results
    return page_params


class QshGenerator:
    def __init__(self, context_path: str) -> None:
        self.context_path = context_path

    def __call__(self, req: requests.PreparedRequest) -> str:
        qsh = self._generate_qsh(req)
        return hashlib.sha256(qsh.encode("utf-8")).hexdigest()

    def _generate_qsh(self, req: requests.PreparedRequest) -> str:
        # requests_jwt calls this with a prepared request, so url and method are set.
        url = cast(str, req.url)
        method = cast(str, req.method)
        parse_result = urlparse(url)

        path = (
            parse_result.path[len(self.context_path) :]
            if len(self.context_path) > 1
            else parse_result.path
        )

        # create canonical query string according to docs at:
        # https://developer.atlassian.com/cloud/jira/platform/understanding-jwt-for-connect-apps/#qsh
        params = parse_qs(parse_result.query, keep_blank_values=True)
        joined = {
            key: ",".join(self._sort_and_quote_values(params[key])) for key in params
        }
        query = "&".join(f"{key}={joined[key]}" for key in sorted(joined.keys()))

        qsh = f"{method.upper()}&{path}&{query}"
        return qsh

    def _sort_and_quote_values(self, values: list[str]) -> list[str]:
        ordered_values = sorted(values)
        return [quote(value, safe="~") for value in ordered_values]


def _can_replay(request: requests.PreparedRequest) -> bool:
    """Whether the request can be sent again, i.e. its body is not a consumed stream."""
    return request.body is None or isinstance(request.body, (bytes, str))


class JiraCookieAuth(AuthBase):
    """Jira Cookie Authentication.

    Allows using cookie authentication as described by `jira api docs <https://developer.atlassian.com/server/jira/platform/cookie-based-authentication/>`_
    """

    def __init__(
        self, session: ResilientSession, session_api_url: str, auth: tuple[str, str]
    ):
        """Cookie Based Authentication.

        Args:
            session (ResilientSession): The Session object to communicate with the API.
            session_api_url (str): The session api url to use.
            auth (Tuple[str, str]): The username, password tuple.
        """
        self._session = session
        self._session_api_url = session_api_url  # e.g ."/rest/auth/1/session"
        self.__auth = auth
        # Per thread, because FuturesSession (async_) sends from worker threads.
        self._local = threading.local()

    @property
    def cookies(self) -> RequestsCookieJar:
        return self._session.cookies

    def __call__(self, request: requests.PreparedRequest) -> requests.PreparedRequest:
        request.register_hook("response", self.handle_401)
        return request

    def init_session(self) -> None:
        """Initialise the Session object's cookies, so we can use the session cookie.

        Raises HTTPError if the post returns an erroring http response
        """
        username, password = self.__auth
        authentication_data = {"username": username, "password": password}
        r = self._session.post(  # this also goes through the handle_401() hook
            self._session_api_url, data=json.dumps(authentication_data)
        )
        r.raise_for_status()

    def handle_401(
        self, response: requests.Response, **kwargs: Any
    ) -> requests.Response:
        """Refresh cookies if the session cookie has expired. Then retry the request.

        Args:
            response (requests.Response): the response with the possible 401 to handle

        Returns:
            requests.Response
        """
        if (
            response.status_code != 401
            or getattr(self._local, "retrying", False)
            or not _can_replay(response.request)
        ):
            return response
        LOG.info("Trying to refresh the cookie auth session...")
        # init_session() and the retry both pass back through this hook.
        self._local.retrying = True
        try:
            self.init_session()
            return self.process_original_request(response.request.copy(), **kwargs)
        finally:
            self._local.retrying = False

    def process_original_request(
        self, original_request: requests.PreparedRequest, **kwargs: Any
    ) -> requests.Response:
        self.update_cookies(original_request)
        return self.send_request(original_request, **kwargs)

    def update_cookies(self, original_request: requests.PreparedRequest) -> None:
        # Cookie header needs first to be deleted for the header to be updated using the
        # prepare_cookies method. See request.PrepareRequest.prepare_cookies
        if "Cookie" in original_request.headers:
            del original_request.headers["Cookie"]
        original_request.prepare_cookies(self.cookies)

    def send_request(
        self, request: requests.PreparedRequest, **kwargs: Any
    ) -> requests.Response:
        return self._session.send(request, **kwargs)


class TokenAuth(AuthBase):
    """Bearer Token Authentication.

    Passing the ``session`` that uses this auth enables the single retry in
    :py:meth:`handle_401`.
    """

    def __init__(self, token: str, session: requests.Session | None = None):
        self._token = token
        self._session = session

    def __call__(self, r: requests.PreparedRequest) -> requests.PreparedRequest:
        r.headers["authorization"] = f"Bearer {self._token}"
        r.register_hook("response", self.handle_401)
        return r

    def handle_401(
        self, response: requests.Response, **kwargs: Any
    ) -> requests.Response:
        """Return the response, or for a 401 see :py:meth:`_handle_jraserver_76340`."""
        if response.status_code != 401:
            return response
        return self._handle_jraserver_76340(response, **kwargs)

    def _handle_jraserver_76340(
        self, response: requests.Response, **kwargs: Any
    ) -> requests.Response:
        """Resend a 401 that carried cookies once, without them.

        Jira Data Center can reject a valid token with 401 when the request also
        sends a session cookie the server no longer recognizes, with the error
        "os_authType was 'any' and an invalid cookie was sent". The same token
        authenticates on its own. The suspected upstream bug is JRASERVER-76340,
        fixed in 9.12.26, 10.1.2 and 10.2.0:
        https://jira.atlassian.com/browse/JRASERVER-76340

        Session cookies are cleared from the jar so later requests start a new
        session. The resend carries no Cookie header at all, so it cannot reach
        this path again, even if long-lived cookies remain in the jar.

        Requests whose body is a stream are not resent, as it has been consumed.
        Without a session there is nothing to resend through, so this warns and
        returns the 401 unchanged.
        """
        request = response.request
        if "Cookie" not in request.headers or not _can_replay(request):
            return response
        if self._session is None:
            warnings.warn(
                "Token auth got a 401 on a request that sent cookies. Jira Data"
                " Center can reject a valid token when it no longer recognizes the"
                " session cookie (suspected JRASERVER-76340). Pass the session to"
                " TokenAuth to retry such requests once without cookies.",
                UserWarning,
                stacklevel=3,
            )
            return response
        LOG.info("Retrying token auth 401 without cookies...")
        self._session.cookies.clear_session_cookies()
        retry = request.copy()
        del retry.headers["Cookie"]
        return self._session.send(retry, **kwargs)


# Avatar formats Jira documents for upload. Cloud lists JPEG, GIF and PNG:
# https://developer.atlassian.com/cloud/jira/platform/rest/v2/api-group-avatars/#api-rest-api-2-universal-avatar-type-type-owner-entityid-post
# Data Center adds BMP and WBMP:
# https://docs.atlassian.com/software/jira/docs/api/REST/9.17.5/#api/2/project-storeTemporaryAvatar
# WBMP has no magic number, so _is_wbmp checks for it separately.
_AVATAR_SIGNATURES = (
    (b"\xff\xd8\xff", "image/jpeg"),
    (b"\x89PNG\r\n\x1a\n", "image/png"),
    (b"GIF87a", "image/gif"),
    (b"GIF89a", "image/gif"),
    (b"BM", "image/bmp"),
)


def _is_wbmp(buff: bytes) -> bool:
    """Check for a type 0 WBMP: two zero header bytes, then width and height.

    WBMP has no magic number, so the declared dimensions must account for
    exactly the remaining bytes (one bit per pixel, rows padded to a byte).
    """
    if buff[:2] != b"\0\0":
        return False
    pos = 2
    dims = []
    for _ in range(2):
        value = 0
        while True:
            if pos >= len(buff):
                return False
            byte = buff[pos]
            pos += 1
            value = (value << 7) | (byte & 0x7F)
            if not byte & 0x80:
                break
        dims.append(value)
    width, height = dims
    return width > 0 and height > 0 and len(buff) - pos == (width + 7) // 8 * height


class JIRA:
    """User interface to Jira.

    Clients interact with Jira by constructing an instance of this object and calling its methods.
    For addressable resources in Jira -- those with "self" links -- an appropriate subclass of
    :py:class:`jira.resources.Resource` will be returned with customized ``update()`` and ``delete()`` methods,
    along with attribute access to fields. This means that calls of the form ``issue.fields.summary`` will be resolved into the proper lookups to return
    the JSON value at that mapping. Methods that do not return resources will return a dict constructed from the JSON response or a scalar value;
    see each method's documentation for details on what that method returns.

    Without any arguments, this client will connect anonymously to the Jira instance started by the Atlassian Plugin SDK from one of the
    'atlas-run', ``atlas-debug`` or ``atlas-run-standalone`` commands. By default, this instance runs at ``http://localhost:2990/jira``.
    The ``options`` argument can be used to set the Jira instance to use.

    Authentication is handled with the ``basic_auth`` argument. If authentication is supplied (and is accepted by Jira), the client will remember it for subsequent requests.

    For quick command line access to a server, see the ``jirashell`` script included with this distribution.

    The easiest way to instantiate is using ``j = JIRA("https://jira.atlassian.com")``
    """

    DEFAULT_OPTIONS = {
        "server": "http://localhost:2990/jira",
        "auth_url": "/rest/auth/1/session",
        "context_path": "/",
        "rest_path": "api",
        "rest_api_version": "2",
        "agile_rest_path": AgileResource.AGILE_BASE_REST_PATH,
        "agile_rest_api_version": "1.0",
        "verify": True,
        "resilient": True,
        "async": False,
        "async_workers": 5,
        "client_cert": None,
        "check_update": False,
        # amount of seconds to wait for loading a resource after updating it
        # used to avoid server side caching issues, used to be 4 seconds.
        "delay_reload": 0,
        "headers": {
            "Cache-Control": "no-cache",
            # 'Accept': 'application/json;charset=UTF-8',  # default for REST
            "Content-Type": "application/json",  # ;charset=UTF-8',
            # 'Accept': 'application/json',  # default for REST
            # 'Pragma': 'no-cache',
            # 'Expires': 'Thu, 01 Jan 1970 00:00:00 GMT'
            "X-Atlassian-Token": "no-check",
        },
        "default_batch_size": {
            Resource: 100,
        },
    }

    checked_version = False

    # TODO(ssbarnea): remove these two variables and use the ones defined in resources
    JIRA_BASE_URL = Resource.JIRA_BASE_URL
    AGILE_BASE_URL = AgileResource.AGILE_BASE_URL
    # The sprint report is only served by the private GreenHopper API, which
    # ignores the agile_rest_path option.
    GREENHOPPER_BASE_URL = "{server}/rest/greenhopper/1.0/{path}"

    def __init__(
        self,
        server: str | None = None,
        options: dict[str, str | bool | Any] | None = None,
        basic_auth: tuple[str, str] | None = None,
        token_auth: str | None = None,
        oauth: dict[str, Any] | None = None,
        jwt: dict[str, Any] | None = None,
        kerberos: bool = False,
        kerberos_options: dict[str, Any] | None = None,
        validate: bool = False,
        get_server_info: bool = True,
        async_: bool = False,
        async_workers: int = 5,
        logging: bool = True,
        max_retries: int = 3,
        proxies: Any | None = None,
        timeout: None | float | tuple[float, float] | tuple[float, None] | None = None,
        auth: tuple[str, str] | AuthBase | None = None,
        default_batch_sizes: dict[type[Resource], int | None] | None = None,
        max_retry_delay: int = 60,
        session: requests.Session | None = None,
    ) -> None:
        """Construct a Jira client instance.

        Without any arguments, this client will connect anonymously to the Jira instance started by the Atlassian Plugin SDK from one
        of the 'atlas-run', ``atlas-debug`` or ``atlas-run-standalone`` commands.
        By default, this instance runs at ``http://localhost:2990/jira``. The ``options`` argument can be used to set the Jira instance to use.

        Authentication is handled with the ``basic_auth``  or ``token_auth`` argument.
        If authentication is supplied (and is accepted by Jira), the client will remember it for subsequent requests.

        For quick command line access to a server, see the ``jirashell`` script included with this distribution.

        The easiest way to instantiate is using ``j = JIRA("https://jira.atlasian.com")``

        Args:
            server (Optional[str]): The server address and context path to use. Defaults to ``http://localhost:2990/jira``.
            options (Optional[Dict[str, bool, Any]]): Specify the server and properties this client will use.
              Use a dict with any of the following properties:

                * server -- the server address and context path to use. Defaults to ``http://localhost:2990/jira``.
                * rest_path -- the root REST path to use. Defaults to ``api``, where the Jira REST resources live.
                * rest_api_version -- the version of the REST resources under rest_path to use. Defaults to ``2``.
                * agile_rest_path - the REST path to use for Jira Agile requests. Defaults to ``agile``.
                * verify (Union[bool, str]) -- Verify SSL certs. (Default: ``True``).
                  Or path to a CA_BUNDLE file or directory with certificates of trusted CAs, for the `requests` library to use.
                * client_cert (Union[str, Tuple[str,str]]) -- Path to file with both cert and key or a tuple of (cert,key), for the `requests` library to use for client side SSL.
                * check_update -- Check whether using the newest python-jira library version.
                * headers -- a dict to update the default headers the session uses for all API requests.

            basic_auth (Optional[Tuple[str, str]]): A tuple of username and password to use when establishing a session via HTTP BASIC authentication.

            token_auth (Optional[str]): A string containing the token necessary for (PAT) bearer token authorization.

            oauth (Optional[Any]): A dict of properties for OAuth authentication. The following properties are required:

                * access_token -- OAuth access token for the user
                * access_token_secret -- OAuth access token secret to sign with the key
                * consumer_key -- key of the OAuth application link defined in Jira
                * key_cert -- private key file to sign requests with (should be the pair of the public key supplied to Jira in the OAuth application link)
                * signature_method (Optional) -- The signature method to use with OAuth. Defaults to oauthlib.oauth1.SIGNATURE_HMAC_SHA1

            kerberos (bool): True to enable Kerberos authentication. (Default: ``False``)
            kerberos_options (Optional[Dict[str,str]]): A dict of properties for Kerberos authentication.
              The following properties are possible:

                * mutual_authentication -- string DISABLED or OPTIONAL.

                Example kerberos_options structure: ``{'mutual_authentication': 'DISABLED'}``

            jwt (Optional[Any]): A dict of properties for JWT authentication supported by Atlassian Connect.
              The following properties are required:

                * secret -- shared secret as delivered during 'installed' lifecycle event
                  (see https://developer.atlassian.com/static/connect/docs/latest/modules/lifecycle.html for details)
                * payload -- dict of fields to be inserted in the JWT payload, e.g. 'iss'

                Example jwt structure: ``{'secret': SHARED_SECRET, 'payload': {'iss': PLUGIN_KEY}}``

            validate (bool): True makes your credentials first to be validated. Remember that if you are accessing Jira as anonymous it will fail. (Default: ``False``).
            get_server_info (bool): True fetches server version info first to determine if some API calls are available. (Default: ``True``).
            async_ (bool): True enables async requests for those actions where we implemented it, like issue update() or delete(). (Default: ``False``).
            async_workers (int): Set the number of worker threads for async operations.
            timeout (Optional[Union[Union[float, int], Tuple[float, float]]]): Set a connect/read timeout for the underlying calls to Jira.
              Obviously this means that you cannot rely on the return code when this is enabled.
            max_retries (int): Sets the amount Retries for the HTTP sessions initiated by the client. (Default: ``3``)
            proxies (Optional[Any]): Sets the proxies for the HTTP session.
            session (Optional[requests.Session]): Use a pre-configured requests session for API calls.
            auth (Optional[Union[Tuple[str, str], requests.auth.AuthBase]]): Set cookie auth credentials or a custom requests authentication handler.
            logging (bool): True enables loglevel to info => else critical. (Default: ``True``)
            default_batch_sizes (Optional[Dict[Type[Resource], Optional[int]]]): Manually specify the batch-sizes for
              the paginated retrieval of different item types. `Resource` is used as a fallback for every item type not
              specified. If an item type is mapped to `None` no fallback occurs, instead the JIRA-backend will use its
              default batch-size. By default all Resources will be queried in batches of 100. E.g., setting this to
              ``{Issue: 500, Resource: None}`` will make :py:meth:`search_issues` query Issues in batches of 500, while
              every other item type's batch-size will be controlled by the backend. (Default: None)
            max_retry_delay (int): Sets the maximum delay in seconds allowed between retries. (Default: ``60``)
        """
        # force a copy of the tuple to be used in __del__() because
        # sys.version_info could have already been deleted in __del__()
        self.sys_version_info = tuple(sys.version_info)
        if options is None:
            options = {}
            if server and isinstance(server, dict):
                warnings.warn(
                    "Old API usage, use JIRA(url) or JIRA(options={'server': url}, when using dictionary always use named parameters.",
                    DeprecationWarning,
                )
                options = server
                server = ""

        if server:
            options["server"] = server
        if async_:
            options["async"] = async_
            options["async_workers"] = async_workers

        LOG.setLevel(_logging.INFO if logging else _logging.CRITICAL)
        self.log = LOG

        self._options: dict[str, Any] = copy.deepcopy(JIRA.DEFAULT_OPTIONS)

        if default_batch_sizes:
            self._options["default_batch_size"].update(default_batch_sizes)

        if "headers" in options:
            headers = copy.copy(options["headers"])
            del options["headers"]
        else:
            headers = {}

        self._options.update(options)
        self._options["headers"].update(headers)
        if self._options["async"] and self._futures_session_class() is None:
            warnings.warn(
                "async option requires requests-futures to be installed. "
                "falling back to synchronous implementation.\n"
                "to enable async, install the 'async' extra, e.g. pip install jira[async]",
                stacklevel=2,
            )
            self._options["async"] = False

        self._rank = None

        # Rip off trailing slash since all urls depend on that
        assert isinstance(self._options["server"], str)  # to help mypy
        if self._options["server"].endswith("/"):
            self._options["server"] = self._options["server"][:-1]

        context_path = urlparse(self.server_url).path
        if len(context_path) > 0:
            self._options["context_path"] = context_path

        assert isinstance(self._options["headers"], dict)  # for mypy benefit

        # Create Session object and update with config options first
        self._session = session or ResilientSession(
            timeout=timeout, max_retries=max_retries, max_retry_delay=max_retry_delay
        )
        # Add the client authentication certificate to the request if configured
        if session is None or "client_cert" in options:
            self._add_client_cert_to_session()
        # Add the SSL Cert to the request if configured
        if session is None or "verify" in options:
            self._add_ssl_cert_verify_strategy_to_session()

        self._session.headers.update(self._options["headers"])

        if "cookies" in self._options:
            self._session.cookies.update(self._options["cookies"])

        if proxies:
            self._session.proxies = proxies

        # Setup the Auth last,
        # so that if any handlers take a copy of the session obj it will be ready
        if oauth:
            self._create_oauth_session(oauth)
        elif basic_auth:
            self._create_http_basic_session(*basic_auth)
        elif jwt:
            self._create_jwt_session(jwt)
        elif token_auth:
            self._create_token_session(token_auth)
        elif kerberos:
            self._create_kerberos_session(kerberos_options=kerberos_options)
        elif auth:
            if isinstance(auth, AuthBase):
                self._session.auth = auth
            else:
                self._create_cookie_auth(auth)
                # always log in for cookie based auth, as we need a first request to be logged in
                validate = True

        self.auth = auth
        if validate:
            # This will raise an Exception if you are not allowed to login.
            # It's better to fail faster than later.
            user = self.session()
            if user.raw is None:
                auth_method = (
                    oauth or basic_auth or jwt or kerberos or auth or "anonymous"
                )
                raise JIRAError(f"Can not log in with {auth_method}")

        self.deploymentType = None
        if get_server_info:
            # We need version in order to know what API calls are available or not
            si = self.server_info()
            try:
                self._version = tuple(si["versionNumbers"])
            except Exception as e:
                self.log.error("invalid server_info: %s", si)
                raise e
            self.deploymentType = si.get("deploymentType")
        else:
            self._version = (0, 0, 0)

        if self._options["check_update"] and not JIRA.checked_version:
            self._check_update_()
            JIRA.checked_version = True

        self._fields_cache_value: dict[str, str] = {}  # access via self._fields_cache

    @property
    def _fields_cache(self) -> dict[str, str]:
        """Cached dictionary of {Field Name: Field ID}. Lazy loaded."""
        if not self._fields_cache_value:
            self._update_fields_cache()
        return self._fields_cache_value

    def _translate_field_names(self, fields: list[str]) -> dict[str, str]:
        """Replace JQL field names in ``fields`` with field ids, in place.

        ``*all``, ``*navigable`` and ``-field`` exclusions need no lookup, so a
        list made only of those skips the ``/field`` request behind the cache.

        Returns:
            Dict[str, str]: field id to the name the caller asked for, used to
            add that name as an alias on the returned issues.
        """
        untranslate: dict[str, str] = {}
        if all(field.startswith(("*", "-")) for field in fields):
            return untranslate
        # An empty cache requests /field again on every access, so read it once.
        cache = self._fields_cache
        for i, field in enumerate(fields):
            if field in cache:
                untranslate[cache[field]] = field
                fields[i] = cache[field]
        return untranslate

    @staticmethod
    def _add_field_aliases(
        issues: Iterable[Issue], untranslate: dict[str, str]
    ) -> None:
        """Copy each translated field in ``raw["fields"]`` to the name the caller asked for.

        Args:
            issues (Iterable[Issue]): issues returned for the translated fields
            untranslate (Dict[str, str]): field id to name, from :py:meth:`_translate_field_names`
        """
        for issue in issues:
            if not issue.raw:
                continue
            raw_fields = issue.raw.get("fields", {})
            for field_id, name in untranslate.items():
                if field_id in raw_fields:
                    raw_fields[name] = raw_fields[field_id]

    def _update_fields_cache(self) -> None:
        """Update the cache used for `self._fields_cache`."""
        self._fields_cache_value = {}
        for f in self.fields():
            if "clauseNames" in f:
                for name in f["clauseNames"]:
                    self._fields_cache_value[name] = f["id"]

    @property
    def server_url(self) -> str:
        """Return the server url.

        Returns:
            str
        """
        return str(self._options["server"])

    @property
    def _is_cloud(self) -> bool:
        """Return whether we are on a Cloud based Jira instance."""
        return self.deploymentType in ("Cloud",)

    def _create_cookie_auth(self, auth: tuple[str, str]) -> None:
        warnings.warn(
            "Use OAuth or Token based authentication "
            + "instead of Cookie based Authentication.",
            DeprecationWarning,
        )
        self._session.auth = JiraCookieAuth(
            session=self._session,
            session_api_url="{server}{auth_url}".format(**self._options),
            auth=auth,
        )

    def _check_update_(self) -> None:
        """Check if the current version of the library is outdated."""
        try:
            data = requests.get(
                "https://pypi.python.org/pypi/jira/json", timeout=2.001
            ).json()

            released_version = data["info"]["version"]
            if parse_version(released_version) > parse_version(__version__):
                warnings.warn(
                    f"You are running an outdated version of Jira Python {__version__}. Current version is {released_version}. Do not file any bugs against older versions."
                )
        except requests.RequestException:
            pass
        except Exception as e:
            self.log.warning(e)

    def __del__(self) -> None:
        """Destructor for JIRA instance."""
        self.close()

    def close(self) -> None:
        session = getattr(self, "_session", None)
        if session is not None:
            try:
                session.close()
            except TypeError:
                # TypeError: "'NoneType' object is not callable" could still happen here
                # because other references are also in the process to be torn down,
                # see warning section in https://docs.python.org/2/reference/datamodel.html#object.__del__
                pass
            # TODO: https://github.com/pycontribs/jira/issues/1881
            self._session = None  # type: ignore[assignment]

    def _check_for_html_error(self, content: str) -> bool:
        # Jira has the bad habit of returning errors in pages with 200 and embedding the
        # error in a huge webpage.
        if "<!-- SecurityTokenMissing -->" in content:
            self.log.warning("Got SecurityTokenMissing")
            raise JIRAError(f"SecurityTokenMissing: {content}")
        return True

    def _get_sprint_field_id(self) -> int:
        sprint_field_name = "Sprint"
        sprint_field_id = [
            f["schema"]["customId"]
            for f in self.fields()
            if f["name"] == sprint_field_name
        ][0]
        return sprint_field_id

    def _fetch_pages(
        self,
        item_type: type[ResourceType],
        items_key: str | None,
        request_path: str,
        startAt: int = 0,
        maxResults: int = 50,
        params: dict[str, Any] | None = None,
        base: str = JIRA_BASE_URL,
        use_post: bool = False,
    ) -> ResultList[ResourceType]:
        """Fetch from a paginated end point.

        Args:
            item_type (Type[Resource]): Type of single item. ResultList of such items will be returned.
            items_key (Optional[str]): Path to the items in JSON returned from server. Set it to None, if response is an array, and not a JSON object.
            request_path (str): path in request URL
            startAt (int): index of the first record to be fetched. (Default: ``0``)
            maxResults (int): Maximum number of items to return. If maxResults evaluates as False, it will try to get all items in batches. (Default:50)
            params (Dict[str, Any]): Params to be used in all requests. Should not contain startAt and maxResults, as they will be added for each request created from this function.
            base (str): base URL to use for the requests.
            use_post (bool): Use POST endpoint instead of GET endpoint.

        Returns:
            ResultList
        """

        def fetch(start_at: int | None, max_results: int | None) -> Any:
            return self._get_json(
                request_path,
                params=_page_params(params, start_at, max_results),
                base=base,
                use_post=use_post,
            )

        def items_in(resource: Any) -> list[ResourceType]:
            return self._get_items_from_page(item_type, items_key, resource)

        batch_size = None if maxResults else self._get_batch_size(item_type)
        resource = fetch(startAt or None, maxResults or batch_size or None)
        items = items_in(resource)
        first = _OffsetPaging.of(resource)
        first_start = startAt or first.start_at or 0

        if maxResults:
            is_last = self._fetch_pages_up_to(
                fetch,
                items_in,
                items,
                start=first_start + len(items),
                max_results=maxResults,
                page_size=first.server_page_size,
                total=first.total,
                is_last=first.is_last,
            )
            return ResultList(
                items, first.start_at, first.max_results, first.total, is_last
            )

        page_size = first.max_results or len(items)
        if batch_size is not None and page_size < batch_size:
            self.log.warning(
                "'batch_size' set to %s, but only received %s items in batch. Falling back to %s.",
                batch_size,
                page_size,
                page_size,
            )
        is_last = first.is_last
        if not is_last:
            futures_session_cls = self._futures_session_class()
            if futures_session_cls is None or first.total is None:
                is_last = self._fetch_remaining_pages(
                    fetch,
                    items_in,
                    items,
                    first_start + page_size,
                    page_size,
                    first.total,
                )
            elif len(items) < first.total:
                items.extend(
                    self._fetch_pages_async(
                        futures_session_cls,
                        items_in,
                        request_path,
                        params,
                        base,
                        use_post,
                        range(first_start + page_size, first.total, page_size),
                        page_size,
                    )
                )
        return ResultList(
            items, first.start_at, first.max_results, first.total, is_last
        )

    def _fetch_remaining_pages(
        self,
        fetch: Callable[[int, int], Any],
        items_in: Callable[[Any], list[ResourceType]],
        items: list[ResourceType],
        start: int,
        page_size: int,
        total: int | None,
    ) -> bool:
        """Extend ``items`` with the pages after the first, ``page_size`` at a time.

        Stops on a short page, on an empty response, on ``isLast``, or once
        ``start`` reaches ``total``. Returns the last page's ``isLast``.
        """
        page_len = len(items)
        is_last = False
        while (
            not is_last and page_len == page_size and (total is None or start < total)
        ):
            resource = fetch(start, page_size)
            if not resource:
                break
            page = items_in(resource)
            items.extend(page)
            page_len = len(page)
            start += page_size
            is_last = resource.get("isLast", False)
        return is_last

    def _fetch_pages_up_to(
        self,
        fetch: Callable[[int, int], Any],
        items_in: Callable[[Any], list[ResourceType]],
        items: list[ResourceType],
        *,
        start: int,
        max_results: int,
        page_size: int | None,
        total: int | None,
        is_last: bool,
    ) -> bool:
        """Extend ``items`` to ``max_results`` items and return the last page's ``isLast``.

        The server may cap the page size below the requested ``maxResults`` (Jira
        Cloud caps searches at 100 items per request), so this keeps asking for
        pages no bigger than the one the server answered with until it has enough
        items, the server runs out, or a page comes back short.
        """
        page_len = len(items)
        while page_size and not is_last and page_len == page_size:
            remaining = max_results - len(items)
            if remaining <= 0 or (total is not None and start >= total):
                break
            resource = fetch(start, min(page_size, remaining))
            if not resource:
                break
            page = items_in(resource)
            items.extend(page)
            page_len = len(page)
            start += page_len
            is_last = resource.get("isLast", False)
        del items[max_results:]
        return is_last

    def _futures_session_class(self) -> type[Any] | None:
        """Return ``FuturesSession`` when async is on and ``requests_futures`` is installed."""
        if not self._options["async"]:
            return None
        try:
            from requests_futures.sessions import FuturesSession
        except ImportError:
            return None
        return FuturesSession

    def _fetch_pages_async(
        self,
        futures_session_cls: type[Any],
        items_in: Callable[[Any], list[ResourceType]],
        request_path: str,
        params: dict[str, Any] | None,
        base: str,
        use_post: bool,
        starts: range,
        page_size: int,
    ) -> list[ResourceType]:
        """Request the pages at ``starts`` concurrently and return their items in order."""
        session = futures_session_cls(
            session=self._session, max_workers=self._options.get("async_workers")
        )
        url = self._get_url(request_path, base=base)
        futures = []
        for start in starts:
            page_params = _page_params(params, start, page_size)
            futures.append(
                session.post(url, data=json.dumps(page_params))
                if use_post
                else session.get(url, params=page_params)
            )
        items: list[ResourceType] = []
        for future in futures:
            resource = json_loads(future.result())
            if resource:
                items.extend(items_in(resource))
        return items

    @cloud_api
    def _fetch_pages_searchToken(
        self,
        item_type: type[ResourceType],
        items_key: str | None,
        request_path: str,
        maxResults: int | Literal[False] = 50,
        params: dict[str, Any] | None = None,
        base: str = JIRA_BASE_URL,
        use_post: bool = False,
    ) -> ResultList[ResourceType]:
        """Fetch from a paginated API endpoint using `nextPageToken`.

        Args:
            item_type (Type[Resource]): Type of single item. Returns a `ResultList` of such items.
            items_key (Optional[str]): Path to the items in JSON returned from the server.
            request_path (str): Path in the request URL.
            maxResults (int): Maximum number of items to return. If maxResults evaluates as False, it will try to get all items in batches. (Default: 50)
            params (Dict[str, Any]): Parameters to be sent with the request.
            base (str): Base URL for the requests.
            use_post (bool): Whether to use POST instead of GET.

        Returns:
            Optional[ResultList]: List of fetched items, ``None`` off Jira Cloud.
        """
        query = dict(params or {})
        token: str | None = query.pop("nextPageToken", None)
        page_size = maxResults or self._get_batch_size(item_type)
        items: list[ResourceType] = []

        while True:
            page_params = dict(query)
            if page_size is not None:
                page_params["maxResults"] = page_size
            if token:
                page_params["nextPageToken"] = token
            response = self._get_json(
                request_path, params=page_params, base=base, use_post=use_post
            )
            page = self._get_items_from_page(item_type, items_key, response)
            items.extend(page)
            token = response.get("nextPageToken")
            if not token or not page:
                break
            if maxResults:
                remaining = maxResults - len(items)
                if remaining <= 0:
                    break
                # The server may cap the page size below the requested maxResults
                # (Jira Cloud caps ``search/jql`` at 100 items per request), so ask
                # for no more than the page size it answered with.
                page_size = min(remaining, len(page))

        if maxResults:
            del items[maxResults:]
        return ResultList(items, _nextPageToken=token)

    def _get_items_from_page(
        self,
        item_type: type[ResourceType],
        items_key: str | None,
        resource: dict[str, Any],
    ) -> list[ResourceType]:
        try:
            return [
                # We need to ignore the type here, as 'Resource' is an option
                item_type(self._options, self._session, raw_issue_json)  # type: ignore
                for raw_issue_json in (resource[items_key] if items_key else resource)
            ]
        except KeyError as e:
            # improving the error text so we know why it happened
            raise KeyError(str(e) + " : " + json.dumps(resource))

    def _get_batch_size(self, item_type: type[ResourceType]) -> int | None:
        """Return the batch size for the given resource type from the options.

        Check if specified item-type has a mapped batch-size, else try to fallback to batch-size assigned to `Resource`, else fallback to Backend-determined batch-size.

        Returns:
           Optional[int]: The batch size to use. When the configured batch size is None, the batch size should be determined by the JIRA-Backend.
        """
        batch_sizes: dict[type[Resource], int | None] = self._options[
            "default_batch_size"
        ]
        try:
            item_type_batch_size = batch_sizes[item_type]
        except KeyError:
            # Cannot find Resource-key -> Fallback to letting JIRA-Backend determine batch-size (=None)
            item_type_batch_size = batch_sizes.get(Resource, None)
        return item_type_batch_size

    # Information about this client

    def client_info(self) -> str:
        """Get the server this client is connected to."""
        return self.server_url

    # Universal resource loading

    def find(
        self, resource_format: str, ids: tuple[str | int, ...] | int | str = ""
    ) -> Resource:
        """Find Resource object for any addressable resource on the server.

        This method is a universal resource locator for any REST-ful resource in Jira. The argument ``resource_format`` is a string of
        the form ``resource``, ``resource/{0}``, ``resource/{0}/sub``, ``resource/{0}/sub/{1}``, etc.
        The format placeholders will be populated from the ``ids`` argument if present. The existing authentication session will be used.

        The return value is an untyped Resource object, which will not support specialized :py:meth:`.Resource.update` or :py:meth:`.Resource.delete` behavior.
        Moreover, it will not know to return an issue Resource if the client uses the resource issue path.
        For this reason, it is intended to support resources that are not included in the standard Atlassian REST API.

        Args:
            resource_format (str): the subpath to the resource string
            ids (tuple[str | int, ...] | int | str): values to substitute in the ``resource_format`` string
        Returns:
            Resource
        """
        resource = Resource(resource_format, self._options, self._session)
        resource.find(ids)
        return resource

    @no_type_check  # FIXME: This function fails type checking, probably a bug or two
    def async_do(self, size: int = 10):
        """Execute all asynchronous jobs and wait for them to finish. By default it will run on 10 threads.

        Args:
            size (int): number of threads to run on.
        """
        if hasattr(self._session, "_async_jobs"):
            self.log.info(
                f"Executing asynchronous {len(self._session._async_jobs)} jobs found in queue by using {size} threads..."
            )
            threaded_requests.map(self._session._async_jobs, size=size)

            # Application properties

    # non-resource
    def application_properties(
        self, key: str | None = None
    ) -> dict[str, Any] | list[dict[str, Any]]:
        """Return the mutable server application properties.

        Args:
            key (Optional[str]): the single property to return a value for
        Returns:
            Union[Dict[str, str], List[Dict[str, str]]]
        """
        params = {}
        if key is not None:
            params["key"] = key
        return self._get_json("application-properties", params=params)

    def set_application_property(self, key: str, value: str) -> Response:
        """Set the application property.

        Args:
            key (str): key of the property to set
            value (str): value to assign to the property
        """
        url = self._get_latest_url("application-properties/" + key)
        payload = {"id": key, "value": value}
        return self._session.put(url, data=json.dumps(payload))

    def applicationlinks(self, cached: bool = True) -> list:
        """List of application links.

        Returns:
            List[Dict]: json, or empty list
        """
        self._applicationlinks: list[dict]  # for mypy benefit
        # if cached, return the last result
        if cached and hasattr(self, "_applicationlinks"):
            return self._applicationlinks

        # url = self._options['server'] + '/rest/applinks/latest/applicationlink'
        url = self.server_url + "/rest/applinks/latest/listApplicationlinks"

        r = self._session.get(url)

        o = json_loads(r)
        if "list" in o and isinstance(o, dict):
            self._applicationlinks = o["list"]
        else:
            self._applicationlinks = []
        return self._applicationlinks

    # Attachments
    def attachment(self, id: str | int) -> Attachment:
        """Get an attachment Resource from the server for the specified ID.

        Args:
            id (str | int): The Attachment ID

        Returns:
            Attachment
        """
        return self._find_for_resource(Attachment, id)

    # non-resource
    def attachment_meta(self) -> dict[str, bool | int]:
        """Get the attachment metadata.

        Return:
            Dict[str, bool | int]: ``enabled`` (bool) and ``uploadLimit`` (int)
        """
        return self._get_json("attachment/meta")

    @translate_resource_args
    def add_attachment(
        self,
        issue: str | int | Issue,
        attachment: str | bytes | BinaryIO,
        filename: str | None = None,
    ) -> Attachment:
        """Attach an attachment to an issue and returns a Resource for it.

        The client will *not* attempt to open or validate the attachment; it expects a file-like object to be ready for its use.
        The user is still responsible for tidying up (e.g., closing the file, killing the socket, etc.)

        Args:
            issue (str | int | Issue): the issue to attach the attachment to
            attachment (str | bytes | BinaryIO): binary file-like object (e.g. ``open(path, "rb")`` or ``BytesIO``)
              to attach to the issue, also works if it is a string with the filename or the raw ``bytes`` of the file.
            filename (str): optional name for the attached file. If omitted, the file object's ``name`` attribute is used.
              If you acquired the file-like object by any other method than ``open()``, or pass ``bytes``, make sure that a name is specified.

        Raises:
            ValueError: if no ``filename`` is given and the attachment is ``bytes`` or a stream without a ``name``.

        Returns:
            Attachment
        """
        close_attachment = False
        attachment_io: BinaryIO
        if isinstance(attachment, str):
            attachment_io = open(attachment, "rb")
            close_attachment = True
        elif isinstance(attachment, bytes):
            if not filename:
                raise ValueError("filename is required when attachment is bytes")
            attachment_io = BytesIO(attachment)
            close_attachment = True
        else:
            attachment_io = attachment
            if isinstance(attachment, BufferedReader) and attachment.mode != "rb":
                self.log.warning(
                    f"{attachment.name} was not opened in 'rb' mode, attaching file may fail."
                )

        fname = filename
        stream_name = getattr(attachment_io, "name", None)
        if not fname and isinstance(stream_name, str):
            fname = os.path.basename(stream_name)
        if not fname:
            raise ValueError(
                "filename is required when attachment is a stream without a name"
            )

        def generate_multipartencoded_request_args() -> tuple[
            MultipartEncoder, CaseInsensitiveDict
        ]:
            """Returns MultipartEncoder stream of attachment, and the header."""
            attachment_io.seek(0)
            encoded_data = MultipartEncoder(
                fields={"file": (fname, attachment_io, "application/octet-stream")}
            )
            request_headers = CaseInsensitiveDict(
                {
                    "content-type": encoded_data.content_type,
                    "X-Atlassian-Token": "no-check",
                }
            )
            return encoded_data, request_headers

        class RetryableMultipartEncoder(PrepareRequestForRetry):
            def prepare(
                self, original_request_kwargs: CaseInsensitiveDict
            ) -> CaseInsensitiveDict:
                encoded_data, request_headers = generate_multipartencoded_request_args()
                original_request_kwargs["data"] = encoded_data
                original_request_kwargs["headers"] = request_headers
                return super().prepare(original_request_kwargs)

        url = self._get_url(f"issue/{issue}/attachments")
        try:
            encoded_data, request_headers = generate_multipartencoded_request_args()
            r = self._session.post(
                url,
                data=encoded_data,
                headers=request_headers,
                _prepare_retry_class=RetryableMultipartEncoder(),  # type: ignore[call-arg] # ResilientSession handles
            )
        finally:
            if close_attachment:
                attachment_io.close()

        js: dict[str, Any] | list[dict[str, Any]] = json_loads(r)
        if not js or not isinstance(js, Iterable):
            raise JIRAError(f"Unable to parse JSON: {js}. Failed to add attachment?")
        jira_attachment = Attachment(
            self._options, self._session, js[0] if isinstance(js, list) else js
        )
        if jira_attachment.size == 0:
            raise JIRAError(
                "Added empty attachment?!: "
                + f"Response: {r}\nAttachment: {jira_attachment}"
            )
        return jira_attachment

    def delete_attachment(self, id: str | int) -> Response:
        """Delete attachment by id.

        Args:
            id (str | int): ID of the attachment to delete

        Returns:
            Response
        """
        url = self._get_url("attachment/" + str(id))
        return self._session.delete(url)

    # Components

    def component(self, id: str | int) -> Component:
        """Get a component Resource from the server.

        Args:
            id (str | int): ID of the component to get
        """
        return self._find_for_resource(Component, id)

    @translate_resource_args
    def create_component(
        self,
        name: str,
        project: str | Project,
        description: str | None = None,
        leadUserName: str | None = None,
        assigneeType: str | None = None,
        isAssigneeTypeValid: bool = False,
    ) -> Component:
        """Create a component inside a project and return a Resource for it.

        Args:
            name (str): name of the component
            project (str | Project): key of the project to create the component in
            description (str): a description of the component
            leadUserName (Optional[str]): the username of the user responsible for this component
            assigneeType (Optional[str]): see the ComponentBean.AssigneeType class for valid values
            isAssigneeTypeValid (bool): True specifies whether the assignee type is acceptable (Default: ``False``)

        Returns:
            Component
        """
        data = {
            "name": name,
            "project": project.key if isinstance(project, Project) else project,
            "isAssigneeTypeValid": isAssigneeTypeValid,
        }
        if description is not None:
            data["description"] = description
        if leadUserName is not None:
            data["leadUserName"] = leadUserName
        if assigneeType is not None:
            data["assigneeType"] = assigneeType

        url = self._get_url("component")
        r = self._session.post(url, data=json.dumps(data))

        component = Component(self._options, self._session, raw=json_loads(r))
        return component

    def component_count_related_issues(self, id: str | int) -> int:
        """Get the count of related issues for a component.

        Args:
            id (str | int): ID of the component to use
        """
        data: dict[str, Any] = self._get_json(
            "component/" + str(id) + "/relatedIssueCounts"
        )
        return data["issueCount"]

    def delete_component(self, id: str | int) -> Response:
        """Delete component by id.

        Args:
            id (str | int): ID of the component to use

        Returns:
            Response
        """
        url = self._get_url("component/" + str(id))
        return self._session.delete(url)

    # Custom field options

    def custom_field_option(self, id: str | int) -> CustomFieldOption:
        """Get a custom field option Resource from the server.

        Args:
            id (str | int): ID of the custom field to use

        Returns:
            CustomFieldOption
        """
        return self._find_for_resource(CustomFieldOption, id)

    # Dashboards

    def dashboards(
        self, filter: str | None = None, startAt: int = 0, maxResults: int = 20
    ) -> ResultList[Dashboard]:
        """Return a ResultList of Dashboard resources and a ``total`` count.

        Args:
            filter (Optional[str]): either "favourite" or "my", the type of dashboards to return
            startAt (int): index of the first dashboard to return (Default: ``0``)
            maxResults (int): maximum number of dashboards to return. If maxResults set to False, it will try to get all items in batches. (Default: ``20``)

        Returns:
            ResultList[Dashboard]
        """
        params = {}
        if filter is not None:
            params["filter"] = filter
        return self._fetch_pages(
            Dashboard,
            "dashboards",
            "dashboard",
            startAt,
            maxResults,
            params,
        )

    def dashboard(self, id: str) -> Dashboard:
        """Get a dashboard Resource from the server.

        Args:
            id (str): ID of the dashboard to get.

        Returns:
            Dashboard
        """
        dashboard = self._find_for_resource(Dashboard, id)
        dashboard.gadgets.extend(self.dashboard_gadgets(id) or [])
        return dashboard

    @cloud_api
    @experimental_atlassian_api
    def create_dashboard(
        self,
        name: str,
        description: str | None = None,
        edit_permissions: list[dict] | list | None = None,
        share_permissions: list[dict] | list | None = None,
    ) -> Dashboard:
        """Create a new dashboard and return a dashboard resource for it.

        Args:
            name (str): Name of the new dashboard `required`.
            description (Optional[str]): Useful human-readable description of the new dashboard.
            edit_permissions (list | list[dict]): A list of permissions dicts `required`
                though can be an empty list.
            share_permissions (list | list[dict]): A list of permissions dicts `required`
                though can be an empty list.

        Returns:
            Optional[Dashboard]: ``None`` off Jira Cloud or when Atlassian has removed the experimental endpoint.
        """
        data: dict[str, Any] = remove_empty_attributes(
            {
                "name": name,
                "editPermissions": edit_permissions or [],
                "sharePermissions": share_permissions or [],
                "description": description,
            }
        )
        url = self._get_url("dashboard")
        r = self._session.post(url, data=json.dumps(data))

        raw_dashboard_json: dict[str, Any] = json_loads(r)
        return Dashboard(self._options, self._session, raw=raw_dashboard_json)

    @cloud_api
    @experimental_atlassian_api
    def copy_dashboard(
        self,
        id: str,
        name: str,
        description: str | None = None,
        edit_permissions: list[dict] | list | None = None,
        share_permissions: list[dict] | list | None = None,
    ) -> Dashboard:
        """Copy an existing dashboard.

        Args:
          id (str): The ``id`` of the ``Dashboard`` to copy.
          name (str): Name of the new dashboard `required`.
          description (Optional[str]): Useful human-readable description of the new dashboard.
          edit_permissions (list | list[dict]): A list of permissions dicts `required`
            though can be an empty list.
          share_permissions (list | list[dict]): A list of permissions dicts `required`
            though can be an empty list.

        Returns:
          Optional[Dashboard]: ``None`` off Jira Cloud or when Atlassian has removed the experimental endpoint.
        """
        data: dict[str, Any] = remove_empty_attributes(
            {
                "name": name,
                "editPermissions": edit_permissions or [],
                "sharePermissions": share_permissions or [],
                "description": description,
            }
        )
        url = self._get_url("dashboard")
        url = f"{url}/{id}/copy"
        r = self._session.post(url, json=data)

        raw_dashboard_json: dict[str, Any] = json_loads(r)
        return Dashboard(self._options, self._session, raw=raw_dashboard_json)

    @cloud_api
    @experimental_atlassian_api
    def update_dashboard_automatic_refresh_minutes(
        self, id: str, minutes: int
    ) -> Response:
        """Update the automatic refresh interval of a dashboard.

        Args:
          id (str): The ``id`` of the ``Dashboard`` to copy.
          minutes (int): The frequency of the dashboard automatic refresh in minutes.

        Returns:
          Optional[Response]: ``None`` off Jira Cloud or when Atlassian has removed the experimental endpoint.
        """
        # The payload expects milliseconds, we are doing a conversion
        # here as a convenience. Additionally, if the value is `0` then we are setting
        # to `None` which will serialize to `null` in `json` which is what is
        # expected if the user wants to turn it off.

        value = minutes * 60000 if minutes else None
        data = {"automaticRefreshMs": value}

        url = self._get_internal_url(f"dashboards/{id}/automatic-refresh-ms")
        return self._session.put(url, json=data)

    def dashboard_item_property_keys(
        self, dashboard_id: str, item_id: str
    ) -> ResultList[DashboardItemPropertyKey]:
        """Return a ResultList of a Dashboard gadget's property keys.

        Args:
          dashboard_id (str): ID of dashboard.
          item_id (str): ID of dashboard item (``DashboardGadget``).

        Returns:
            ResultList[DashboardItemPropertyKey]
        """
        return self._fetch_pages(
            DashboardItemPropertyKey,
            "keys",
            f"dashboard/{dashboard_id}/items/{item_id}/properties",
        )

    def dashboard_item_property(
        self, dashboard_id: str, item_id: str, property_key: str
    ) -> DashboardItemProperty:
        """Get the item property for a specific dashboard item (DashboardGadget).

        Args:
          dashboard_id (str):  of the dashboard.
          item_id (str): ID of the item (``DashboardGadget``) on the dashboard.
          property_key (str): KEY of the gadget property.

        Returns:
            DashboardItemProperty
        """
        dashboard_item_property = self._find_for_resource(
            DashboardItemProperty, (dashboard_id, item_id, property_key)
        )
        return dashboard_item_property

    def set_dashboard_item_property(
        self, dashboard_id: str, item_id: str, property_key: str, value: dict[str, Any]
    ) -> DashboardItemProperty:
        """Set a dashboard item property.

        Args:
          dashboard_id (str): Dashboard id.
          item_id (str): ID of dashboard item (``DashboardGadget``) to add property_key to.
          property_key (str): The key of the property to set.
          value (dict[str, Any]): The dictionary containing the value of the property key.

        Returns:
          DashboardItemProperty
        """
        url = self._get_url(
            f"dashboard/{dashboard_id}/items/{item_id}/properties/{property_key}"
        )
        r = self._session.put(url, json=value)

        if not r.ok:
            raise JIRAError(status_code=r.status_code, request=r)
        return self.dashboard_item_property(dashboard_id, item_id, property_key)

    @cloud_api
    @experimental_atlassian_api
    def dashboard_gadgets(self, dashboard_id: str) -> list[DashboardGadget]:
        """Return a list of DashboardGadget resources for the specified dashboard.

        Args:
          dashboard_id (str): the ``dashboard_id`` of the dashboard to get gadgets for

        Returns:
          Optional[list[DashboardGadget]]: ``None`` off Jira Cloud or when Atlassian has removed the experimental endpoint.
        """
        gadgets: list[DashboardGadget] = []
        gadgets = self._fetch_pages(
            DashboardGadget, "gadgets", f"dashboard/{dashboard_id}/gadget"
        )
        for gadget in gadgets:
            for dashboard_item_key in self.dashboard_item_property_keys(
                dashboard_id, gadget.id
            ):
                gadget.item_properties.append(
                    self.dashboard_item_property(
                        dashboard_id, gadget.id, dashboard_item_key.key
                    )
                )

        return gadgets

    @cloud_api
    @experimental_atlassian_api
    def all_dashboard_gadgets(self) -> ResultList[DashboardGadget]:
        """Return a ResultList of available DashboardGadget resources and a ``total`` count.

        Returns:
            Optional[ResultList[DashboardGadget]]: ``None`` off Jira Cloud or when Atlassian has removed the experimental endpoint.
        """
        return self._fetch_pages(DashboardGadget, "gadgets", "dashboard/gadgets")

    @cloud_api
    @experimental_atlassian_api
    def add_gadget_to_dashboard(
        self,
        dashboard_id: str | Dashboard,
        color: str | None = None,
        ignore_uri_and_module_key_validation: bool | None = None,
        module_key: str | None = None,
        position: dict[str, int] | None = None,
        title: str | None = None,
        uri: str | None = None,
    ) -> DashboardGadget:
        """Add a gadget to a dashboard and return a ``DashboardGadget`` resource.

        Args:
          dashboard_id (str): The ``dashboard_id`` of the dashboard to add the gadget to `required`.
          color (str): The color of the gadget, should be one of: blue, red, yellow,
              green, cyan, purple, gray, or white.
          ignore_uri_and_module_key_validation (bool): Whether to ignore the
              validation of the module key and URI. For example, when a gadget is created
              that is part of an application that is not installed.
          module_key (str): The module to use in the gadget. Mutually exclusive with
              `uri`.
          position (dict[str, int]): A dictionary containing position information like -
              `{"column": 0, "row", 1}`.
          title (str): The title of the gadget.
          uri (str): The uri to the module to use in the gadget. Mutually exclusive
              with `module_key`.

        Returns:
          Optional[DashboardGadget]: ``None`` off Jira Cloud or when Atlassian has removed the experimental endpoint.
        """
        data = remove_empty_attributes(
            {
                "color": color,
                "ignoreUriAndModuleKeyValidation": ignore_uri_and_module_key_validation,
                "module_key": module_key,
                "position": position,
                "title": title,
                "uri": uri,
            }
        )
        url = self._get_url(f"dashboard/{dashboard_id}/gadget")
        r = self._session.post(url, json=data)

        raw_gadget_json: dict[str, Any] = json_loads(r)
        return DashboardGadget(self._options, self._session, raw=raw_gadget_json)

    # Fields

    # non-resource
    def fields(self) -> list[dict[str, Any]]:
        """Return a list of all issue fields.

        Returns:
            List[Dict[str, Any]]
        """
        return self._get_json("field")

    # Filters

    def filter(self, id: int | str) -> Filter:
        """Get a filter Resource from the server.

        Args:
            id (int | str): ID of the filter to get.

        Returns:
            Filter
        """
        return self._find_for_resource(Filter, id)

    def favourite_filters(self) -> list[Filter]:
        """Get a list of filter Resources which are the favorites of the currently authenticated user.

        Returns:
            List[Filter]
        """
        r_json: list[dict[str, Any]] = self._get_json("filter/favourite")
        filters = [
            Filter(self._options, self._session, raw_filter_json)
            for raw_filter_json in r_json
        ]
        return filters

    def create_filter(
        self,
        name: str | None = None,
        description: str | None = None,
        jql: str | None = None,
        favourite: bool | None = None,
        share_permissions: list[dict[str, Any]] | dict[str, Any] | None = None,
    ) -> Filter:
        """Create a new filter and return a filter Resource for it.

        Args:
            name (str): name of the new filter
            description (str): Useful human-readable description of the new filter
            jql (str): query string that defines the filter
            favourite (Optional[bool]): True adds this filter to the current user's favorites (Default: ``None``)
            share_permissions (list[dict[str, Any]] | dict[str, Any] | None): Share permissions to add to
              the new filter, in the format :py:meth:`add_filter_share_permission` takes. (Default: ``None``)
              Jira creates the filter first and then adds each permission with its own request,
              so if one of those requests fails the filter stays, with only the permissions added before it.

        Returns:
            Filter
        """
        data: dict[str, Any] = {}
        if name is not None:
            data["name"] = name
        if description is not None:
            data["description"] = description
        if jql is not None:
            data["jql"] = jql
        if favourite is not None:
            data["favourite"] = favourite
        if share_permissions:
            # Checked before the filter exists, so an old server is not left with
            # a filter that has none of the permissions asked for.
            self._check_filter_share_permission()
        url = self._get_url("filter")
        r = self._session.post(url, data=json.dumps(data))

        raw_filter_json: dict[str, Any] = json_loads(r)

        if share_permissions:
            self.add_filter_share_permission(raw_filter_json["id"], share_permissions)
            return self.filter(raw_filter_json["id"])

        return Filter(self._options, self._session, raw=raw_filter_json)

    def update_filter(
        self,
        filter_id: int | str,
        name: str | None = None,
        description: str | None = None,
        jql: str | None = None,
        favourite: bool | None = None,
    ) -> Filter:
        """Update a filter and return a filter Resource for it.

        Args:
            name (Optional[str]): name of the new filter
            description (Optional[str]): Useful human-readable description of the new filter
            jql (Optional[str]): query string that defines the filter
            favourite (Optional[bool]): True to add this filter to the current user's favorites (Default: ``None``)

        """
        filter = self.filter(filter_id)
        data = {}
        data["name"] = name or filter.name
        if description or hasattr(filter, "description"):
            # Jira omits .description if created with =None !
            data["description"] = description or filter.description
        data["jql"] = jql or filter.jql
        data["favourite"] = favourite or filter.favourite

        url = self._get_url(f"filter/{filter_id}")
        r = self._session.put(
            url, headers={"content-type": "application/json"}, data=json.dumps(data)
        )

        raw_filter_json = json.loads(r.text)
        return Filter(self._options, self._session, raw=raw_filter_json)

    def _check_filter_share_permission(self) -> None:
        # First in the 7.1.0 reference, absent from 7.0.10:
        # https://docs.atlassian.com/software/jira/docs/api/REST/7.1.0/#api/2/filter-addSharePermission
        if not self._is_cloud and self._version < (7, 1, 0):
            raise NotImplementedError(
                "POST filter/{id}/permission needs Jira 7.1 or later,"
                f" this server is {'.'.join(map(str, self._version))}."
            )

    def add_filter_share_permission(
        self,
        filter_id: int | str,
        permission_fields: list[dict[str, Any]] | dict[str, Any],
    ) -> list[dict[str, Any]]:
        """Add share permissions to a given filter.

        Adding a global permission removes all previous permissions from the filter.
        Server and Data Center need Jira 7.1 or later.

        Args:
            filter_id (int | str): the ID of the filter to add permissions for.
            permission_fields (list[dict[str, Any]] | dict[str, Any]): one share permission, or a list of them,
              e.g. ``{"type": "group", "groupname": "jira-users"}``. Jira takes one permission per request,
              so a list is sent as one request each.

        Returns:
            list[dict[str, Any]]: every share permission on the filter after the last one was added.
            Jira Cloud and Server 8.20 answer with that list; a single permission object is wrapped in a list.
        """
        self._check_filter_share_permission()
        if isinstance(permission_fields, dict):
            permission_fields = [permission_fields]

        url = self._get_latest_url(f"filter/{filter_id}/permission")
        current: list[dict[str, Any]] = []
        for permission in permission_fields:
            # Both document the response as every share permission on the filter:
            # https://docs.atlassian.com/software/jira/docs/api/REST/8.20.30/#api/2/filter-addSharePermission
            # https://developer.atlassian.com/cloud/jira/platform/rest/v2/api-group-filter-sharing/#api-rest-api-2-filter-id-permission-post
            r = self._session.post(url, data=json.dumps(permission))
            result = json_loads(r)
            current = result if isinstance(result, list) else [result]
        return current

    # Groups

    def group(self, id: str, expand: Any | None = None) -> Group:
        """Get a group Resource from the server.

        Args:
            id (str): ID of the group to get
            expand (Optional[Any]): Extra information to fetch inside each resource

        Returns:
            Group
        """
        group = Group(self._options, self._session)
        params = {}
        if expand is not None:
            params["expand"] = expand
        group.find(id, params=params)
        return group

    # non-resource
    def groups(
        self,
        query: str | None = None,
        exclude: Any | None = None,
        maxResults: int = 9999,
    ) -> list[str]:
        """Return a list of groups matching the specified criteria.

        Args:
            query (Optional[str]): filter groups by name with this string
            exclude (Optional[Any]): filter out groups by name with this string
            maxResults (int): maximum results to return. (Default: ``9999``)

        Returns:
            List[str]
        """
        params: dict[str, Any] = {}
        groups = []
        if query is not None:
            params["query"] = query
        if exclude is not None:
            params["exclude"] = exclude
        if maxResults is not None:
            params["maxResults"] = maxResults
        for group in self._get_json("groups/picker", params=params)["groups"]:
            groups.append(group["name"])
        return sorted(groups)

    def group_members(self, group: str) -> OrderedDict:
        """Return a hash or users with their information. Requires Jira 6.0 or will raise NotImplemented.

        Args:
            group (str): Name of the group.
        """
        if self._version < (6, 0, 0):
            raise NotImplementedError(
                "Group members is not implemented in Jira before version 6.0,"
                " upgrade the instance, if possible."
            )

        elif self._version < (10, 0, 0):
            params = {"groupname": group, "expand": "users"}
            r = self._get_json("group", params=params)
            size = r["users"]["size"]
            end_index = r["users"]["end-index"]

            while end_index < size - 1:
                params = {
                    "groupname": group,
                    "expand": f"users[{end_index + 1}:{end_index + 50}]",
                }
                r2 = self._get_json("group", params=params)
                for user in r2["users"]["items"]:
                    r["users"]["items"].append(user)
                end_index = r2["users"]["end-index"]
                size = r["users"]["size"]
            users = r["users"]["items"]
        else:
            users = []
            member_params: dict[str, Any] = {"groupname": group}
            while True:
                r = self._get_json("group/member", params=member_params)
                users.extend(r["values"])
                if r.get("isLast", True) or not r["values"]:
                    break
                member_params["startAt"] = r["startAt"] + len(r["values"])

        result = {}
        for user in users:
            # 'id' is likely available only in older JIRA Server,
            # it's not available on newer JIRA Server.
            # 'name' is not available in JIRA Cloud.
            hasId = user.get("id") is not None and user.get("id") != ""
            hasName = user.get("name") is not None and user.get("name") != ""
            result[
                (
                    user["id"]
                    if hasId
                    else user.get("name")
                    if hasName
                    else user.get("accountId")
                )
            ] = {
                "name": user.get("name"),
                "id": user.get("id"),
                "accountId": user.get("accountId"),
                "fullname": user.get("displayName"),
                "email": user.get("emailAddress", "hidden"),
                "active": user.get("active"),
                "timezone": user.get("timezone"),
            }
        return OrderedDict(sorted(result.items(), key=lambda t: t[0]))

    def add_group(self, groupname: str) -> bool:
        """Create a new group in Jira.

        Args:
            groupname (str): The name of the group you wish to create.

        Returns:
            bool: True if successful.
        """
        url = self._get_latest_url("group")

        # implementation based on https://docs.atlassian.com/jira/REST/ondemand/#d2e5173

        x = OrderedDict()

        x["name"] = groupname

        payload = json.dumps(x)

        self._session.post(url, data=payload)

        return True

    def remove_group(self, groupname: str) -> bool:
        """Delete a group from the Jira instance.

        Args:
            groupname (str): The group to be deleted from the Jira instance.

        Returns:
            bool: Returns True on success.
        """
        # implementation based on https://docs.atlassian.com/jira/REST/ondemand/#d2e5173
        url = self._get_latest_url("group")
        x = {"groupname": groupname}
        self._session.delete(url, params=x)
        return True

    # Issues

    def issue(
        self,
        id: Issue | str | int,
        fields: str | list[str] | None = None,
        expand: str | None = None,
        properties: str | None = None,
    ) -> Issue:
        """Get an issue Resource from the server.

        Args:
            id (Issue | str | int): ID or key of the issue to get
            fields (Optional[Union[str, List[str]]]): comma-separated string or list of issue fields to include in the results.
              JQL field names are sent as their field ids, and the returned ``raw["fields"]``
              also holds each value under the name that was asked for.
            expand (Optional[str]): extra information to fetch inside each resource
            properties (Optional[str]): extra properties to fetch inside each result

        Returns:
            Issue
        """
        # this allows us to pass Issue objects to issue()
        if isinstance(id, Issue):
            return id

        issue = Issue(self._options, self._session)

        params = {}
        untranslate: dict[str, str] = {}
        if fields is not None:
            if isinstance(fields, str):
                fields = fields.split(",")
            field_list = [field.strip() for field in fields if field.strip()]
            untranslate = self._translate_field_names(field_list)
            params["fields"] = ",".join(field_list)
        if expand is not None:
            params["expand"] = expand
        if properties is not None:
            params["properties"] = properties
        issue.find(id, params=params)
        self._add_field_aliases([issue], untranslate)
        return issue

    def create_issue(
        self,
        fields: dict[str, Any] | None = None,
        prefetch: bool = True,
        **fieldargs: Any,
    ) -> Issue:
        """Create a new issue and return an issue Resource for it.

        Each keyword argument (other than the predefined ones) is treated as a field name and the argument's value is treated as the
        intended value for that field -- if the fields argument is used, all other keyword arguments will be ignored.

        By default, the client will immediately reload the issue Resource created by this method in order to return a complete Issue object to the caller;
        this behavior can be controlled through the 'prefetch' argument.

        Jira projects may contain many different issue types. Some issue screens have different requirements for fields in a new issue.
        This information is available through the 'createmeta' set of methods.
        Further examples are available here: https://developer.atlassian.com/display/JIRADEV/JIRA+REST+API+Example+-+Create+Issue

        Args:
            fields (Optional[Dict[str, Any]]): a dict containing field names and the values to use. If present, all other keyword arguments will be ignored
            prefetch (bool): True reloads the created issue Resource so all of its data is present in the value returned (Default: ``True``)

        Returns:
            Issue
        """
        data: dict[str, Any] = _field_worker(fields, **fieldargs)

        p = data["fields"]["project"]

        project_id = None
        if isinstance(p, str | int):
            project_id = self.project(str(p)).id
            data["fields"]["project"] = {"id": project_id}

        p = data["fields"]["issuetype"]
        if isinstance(p, int):
            data["fields"]["issuetype"] = {"id": p}
        elif isinstance(p, str):
            data["fields"]["issuetype"] = {
                "id": self.issue_type_by_name(
                    str(p), project=str(project_id) if project_id else None
                ).id
            }

        url = self._get_url("issue")
        r = self._session.post(url, data=json.dumps(data))

        raw_issue_json = json_loads(r)
        if "key" not in raw_issue_json:
            raise JIRAError(
                status_code=r.status_code, response=r, url=url, text=json.dumps(data)
            )
        if prefetch:
            return self.issue(raw_issue_json["key"])
        else:
            return Issue(self._options, self._session, raw=raw_issue_json)

    def create_issues(
        self, field_list: list[dict[str, Any]], prefetch: bool = True
    ) -> list[dict[str, Any]]:
        """Bulk create new issues and return an issue Resource for each successfully created issue.

        See `create_issue` documentation for field information.

        Args:
            field_list (List[Dict[str, Any]]): a list of dicts each containing field names and the values to use. Each dict is an individual issue to create and is subject to its minimum requirements.
            prefetch (bool): True reloads the created issue Resource so all of its data is present in the value returned (Default: ``True``)

        Returns:
            List[Dict[str, Any]]
        """
        data: dict[str, list] = {"issueUpdates": []}
        for field_dict in field_list:
            issue_data: dict[str, Any] = _field_worker(field_dict)
            p = issue_data["fields"]["project"]

            project_id = None
            if isinstance(p, str | int):
                project_id = self.project(str(p)).id
                issue_data["fields"]["project"] = {"id": project_id}

            p = issue_data["fields"]["issuetype"]
            if isinstance(p, int):
                issue_data["fields"]["issuetype"] = {"id": p}
            elif isinstance(p, str):
                issue_data["fields"]["issuetype"] = {
                    "id": self.issue_type_by_name(
                        str(p), project=str(project_id) if project_id else None
                    ).id
                }

            data["issueUpdates"].append(issue_data)

        url = self._get_url("issue/bulk")
        try:
            r = self._session.post(url, data=json.dumps(data))
            raw_issue_json = json_loads(r)
        # Catching case where none of the issues has been created.
        # See https://github.com/pycontribs/jira/issues/350
        except JIRAError as je:
            if je.status_code == 400 and je.response is not None:
                raw_issue_json = json.loads(je.response.text)
            else:
                raise
        issue_list = []
        errors = {}
        for error in raw_issue_json["errors"]:
            errors[error["failedElementNumber"]] = error["elementErrors"]["errors"]
        for index, fields in enumerate(field_list):
            if index in errors:
                issue_list.append(
                    {
                        "status": "Error",
                        "error": errors[index],
                        "issue": None,
                        "input_fields": fields,
                    }
                )
            else:
                issue = raw_issue_json["issues"].pop(0)
                if prefetch:
                    issue = self.issue(issue["key"])
                else:
                    issue = Issue(self._options, self._session, raw=issue)
                issue_list.append(
                    {
                        "status": "Success",
                        "issue": issue,
                        "error": None,
                        "input_fields": fields,
                    }
                )
        return issue_list

    def supports_service_desk(self) -> bool:
        """Returns if the Jira instance supports service desk.

        Returns:
            bool
        """
        url = self.server_url + "/rest/servicedeskapi/info"
        headers = {"X-ExperimentalApi": "opt-in"}
        try:
            r = self._session.get(url, headers=headers)
            return r.status_code == 200
        except JIRAError:
            return False

    def create_customer(self, email: str, displayName: str) -> Customer:
        """Create a new customer and return an issue Resource for it.

        Args:
            email (str): Customer Email
            displayName (str): Customer display name

        Returns:
            Customer
        """
        url = self.server_url + "/rest/servicedeskapi/customer"
        headers = {"X-ExperimentalApi": "opt-in"}
        r = self._session.post(
            url,
            headers=headers,
            data=json.dumps({"email": email, "displayName": displayName}),
        )

        raw_customer_json = json_loads(r)

        if r.status_code != 201:
            raise JIRAError(status_code=r.status_code, request=r)
        return Customer(self._options, self._session, raw=raw_customer_json)

    def service_desks(self) -> list[ServiceDesk]:
        """Get a list of ServiceDesk Resources from the server visible to the current authenticated user.

        Returns:
            List[ServiceDesk]
        """
        url = self.server_url + "/rest/servicedeskapi/servicedesk"
        headers = {"X-ExperimentalApi": "opt-in"}
        r_json = json_loads(self._session.get(url, headers=headers))
        projects = [
            ServiceDesk(self._options, self._session, raw_project_json)
            for raw_project_json in r_json["values"]
        ]
        return projects

    def service_desk(self, id: str) -> ServiceDesk:
        """Get a Service Desk Resource from the server.

        Args:
            id (str): ID or key of the Service Desk to get

        Returns:
            ServiceDesk
        """
        return self._find_for_resource(ServiceDesk, id)

    @no_type_check  # FIXME: This function does not do what it wants to with fieldargs
    def create_customer_request(
        self,
        fields: dict[str, Any] | None = None,
        prefetch: bool = True,
        **fieldargs: Any,
    ) -> Issue:
        """Create a new customer request and return an issue Resource for it.

        Each keyword argument (other than the predefined ones) is treated as a field name and the argument's value is treated as the
        intended value for that field -- if the fields argument is used, all other keyword arguments will be ignored.

        By default, the client will immediately reload the issue Resource created by this method in order to return a complete Issue object to the caller;
        this behavior can be controlled through the 'prefetch' argument.

        Jira projects may contain many issue types. Some issue screens have different requirements for fields in a new issue.
        This information is available through the 'createmeta' set of methods.
        Further examples are available here: https://developer.atlassian.com/display/JIRADEV/JIRA+REST+API+Example+-+Create+Issue

        Args:
            fields (Dict[str, Any]): a dict containing field names and the values to use. If present, all other keyword arguments will be ignored
            prefetch (bool): True reloads the created issue Resource so all of its data is present in the value returned (Default: ``True``)

        Returns:
            Issue
        """
        data = fields

        p = data["serviceDeskId"]
        service_desk = None

        if isinstance(p, str | int):
            service_desk = self.service_desk(p)
        elif isinstance(p, ServiceDesk):
            service_desk = p

        data["serviceDeskId"] = service_desk.id

        p = data["requestTypeId"]
        if isinstance(p, int):
            data["requestTypeId"] = p
        elif isinstance(p, str):
            data["requestTypeId"] = self.request_type_by_name(service_desk, p).id

        url = self.server_url + "/rest/servicedeskapi/request"
        headers = {"X-ExperimentalApi": "opt-in"}
        r = self._session.post(url, headers=headers, data=json.dumps(data))

        raw_issue_json = json_loads(r)
        if "issueKey" not in raw_issue_json:
            raise JIRAError(status_code=r.status_code, request=r)
        if prefetch:
            return self.issue(raw_issue_json["issueKey"])
        else:
            return Issue(self._options, self._session, raw=raw_issue_json)

    def _check_createmeta_issuetypes(self) -> None:
        """Check whether Jira deployment supports the createmeta issuetypes endpoint.

        Raises:
            JIRAError: If the deployment does not support the API endpoint.

        Returns:
            None
        """
        if not self._is_cloud and self._version < (8, 4, 0):
            raise JIRAError(
                f"Unsupported JIRA Server version: {self._version}. "
                "Requires Server/DC 8.4+. Use 'createmeta' instead."
            )

    def createmeta_issuetypes(
        self,
        projectIdOrKey: str | int,
        startAt: int = 0,
        maxResults: int = 50,
    ) -> dict[str, Any]:
        """Get the issue types metadata for a given project, required to create issues.

        .. deprecated:: 3.6.0
            Use :func:`project_issue_types` instead.

        Available on Jira Cloud and on Jira Server / DC 8.4+, where it replaced the more general purpose API 'createmeta'.
        For details see: https://confluence.atlassian.com/jiracore/createmeta-rest-endpoint-to-be-removed-975040986.html

        Args:
            projectIdOrKey (Union[str, int]): id or key of the project for which to get the metadata.
            startAt (int): Index of the first issue to return. (Default: ``0``)
            maxResults (int): Maximum number of issues to return.
              Total number of results is available in the ``total`` attribute of the returned :class:`ResultList`.
              If maxResults evaluates to False, it will try to get all issues in batches. (Default: ``50``)

        Returns:
            Dict[str, Any]
        """
        warnings.warn(
            "'createmeta_issuetypes' is deprecated and will be removed in future releases."
            "Use 'project_issue_types' instead.",
            DeprecationWarning,
            stacklevel=2,
        )
        self._check_createmeta_issuetypes()
        return self._get_json(
            f"issue/createmeta/{projectIdOrKey}/issuetypes",
            params={
                "startAt": startAt,
                "maxResults": maxResults,
            },
        )

    def createmeta_fieldtypes(
        self,
        projectIdOrKey: str | int,
        issueTypeId: str | int,
        startAt: int = 0,
        maxResults: int | Literal[False] = 50,
    ) -> dict[str, Any]:
        """Get the field metadata for a given project and issue type, required to create issues.

        .. deprecated:: 3.6.0
            Use :func:`project_issue_fields` instead.

        Available on Jira Cloud and on Jira Server / DC 8.4+, where it replaced the more general purpose API 'createmeta'.
        For details see: https://confluence.atlassian.com/jiracore/createmeta-rest-endpoint-to-be-removed-975040986.html

        Args:
            projectIdOrKey (Union[str, int]): id or key of the project for which to get the metadata.
            issueTypeId (Union[str, int]): id of the issue type for which to get the metadata.
            startAt (int): Index of the first issue to return. (Default: ``0``)
            maxResults (int): Maximum number of issues to return.
              Total number of results is available in the ``total`` attribute of the returned :class:`ResultList`.
              If maxResults evaluates to False, it will try to get all issues in batches. (Default: ``50``)

        Returns:
            Dict[str, Any]
        """
        warnings.warn(
            "'createmeta_fieldtypes' is deprecated and will be removed in future releases."
            "Use 'project_issue_fields' instead.",
            DeprecationWarning,
            stacklevel=2,
        )
        self._check_createmeta_issuetypes()
        return self._get_json(
            f"issue/createmeta/{projectIdOrKey}/issuetypes/{issueTypeId}",
            params={
                "startAt": startAt,
                "maxResults": maxResults,
            },
        )

    def createmeta(
        self,
        projectKeys: str | Sequence[str] | None = None,
        projectIds: str | Sequence[str | int] = [],
        issuetypeIds: str | Sequence[str | int] | None = None,
        issuetypeNames: str | Sequence[str] | None = None,
        expand: str | None = None,
    ) -> dict[str, Any]:
        """Get the metadata required to create issues, optionally filtered by projects and issue types.

        Args:
            projectKeys (str | Sequence[str] | None): keys of the projects to filter the results with.
              Can be a single value or a comma-delimited string. May be combined with projectIds.
            projectIds (str | Sequence[str | int]): IDs of the projects to filter the results with.
              Can be a single value or a comma-delimited string. May be combined with projectKeys.
            issuetypeIds (str | Sequence[str | int] | None): IDs of the issue types to filter the results with.
              Can be a single value or a comma-delimited string. May be combined with issuetypeNames.
            issuetypeNames (str | Sequence[str] | None): Names of the issue types to filter the results with.
              Can be a single value or a comma-delimited string. May be combined with issuetypeIds.
            expand (Optional[str]): extra information to fetch inside each resource.

        Returns:
            Dict[str, Any]
        """
        if not self._is_cloud:
            if self._version >= (9, 0, 0):
                raise JIRAError(
                    f"Unsupported JIRA version: {self._version}. "
                    "Use 'project_issue_types' and 'project_issue_fields' instead."
                )
            elif self._version >= (8, 4, 0):
                warnings.warn(
                    "This API have been deprecated in JIRA 8.4 and is removed in JIRA 9.0. "
                    "Use 'project_issue_types' and 'project_issue_fields' instead.",
                    DeprecationWarning,
                    stacklevel=2,
                )

        params: dict[str, Any] = {}
        if projectKeys is not None:
            params["projectKeys"] = projectKeys
        if projectIds is not None:
            if isinstance(projectIds, str):
                projectIds = projectIds.split(",")
            params["projectIds"] = projectIds
        if issuetypeIds is not None:
            params["issuetypeIds"] = issuetypeIds
        if issuetypeNames is not None:
            params["issuetypeNames"] = issuetypeNames
        if expand is not None:
            params["expand"] = expand
        return self._get_json("issue/createmeta", params)

    def _get_user_identifier(self, user: User) -> str:
        """Get the unique identifier depending on the deployment type.

        - Cloud: 'accountId'
        - Self Hosted: 'name' (equivalent to username).

        Args:
            user (User): a User object

        Returns:
            str: the User's unique identifier.
        """
        return user.accountId if self._is_cloud else user.name

    def _is_same_user(self, candidate: User, user: str) -> bool:
        email = getattr(candidate, "emailAddress", None)
        return self._get_user_identifier(candidate) == user or (
            isinstance(email, str) and email.lower() == user.lower()
        )

    def _get_user_id(self, user: str | User | None) -> str | None:
        """Internal method for translating a user search (str) to an id.

        Return None and -1 unchanged. A :class:`~jira.resources.User` gives its identifier
        directly. On Cloud, a value that already is an account id is also returned
        unchanged. Anything else runs a user search. A result matches when its identifier
        or email address equals ``user``; on Cloud, an email that finds exactly one account
        also matches. Without a match, the first result is used and a warning says so.

        This function uses :py:meth:`JIRA.search_users` to find the user and then using :py:meth:`JIRA._get_user_identifier` extracts
        the relevant identifier property depending on whether the instance is a Cloud or self-hosted Instance.

        Args:
            user (str | User | None): The search term used for finding a user, a Cloud account id, or a User.
              None, '-1' and -1 are equivalent to 'Unassigned'.

        Raises:
            JIRAError: If any error occurs.

        Returns:
            Optional[str]: The Jira user's identifier. Or "-1" and None unchanged.
        """
        if isinstance(user, User):
            return self._get_user_identifier(user)
        if user in (None, -1, "-1"):
            return user
        if self._is_cloud and isinstance(user, str) and CLOUD_ACCOUNT_ID_RE.match(user):
            # The caller already has the identifier the Cloud API expects. Searching for
            # it would need the "Browse users and groups" global permission, which app
            # and bot accounts commonly do not have.
            return user
        try:
            if self._is_cloud:
                users = self.search_users(query=user, maxResults=20)
            else:
                users = self.search_users(user=user, maxResults=20)

            if len(users) < 1:
                raise JIRAError(f"No matching user found for: '{user}'")

            matches = [u for u in users if self._is_same_user(u, user)]
            if not matches and self._is_cloud and len(users) == 1 and "@" in user:
                # Cloud's user search matches the query against emailAddress, but
                # usually hides that field in the response, so a single account
                # found for an email cannot be checked and is the requested user.
                # https://developer.atlassian.com/cloud/jira/platform/rest/v2/api-group-user-search/#api-rest-api-2-user-search-get
                matches = users
        except Exception as e:
            raise JIRAError(str(e))
        if not matches:
            warnings.warn(
                f"No user with identifier {user!r}; using first search result. "
                "Pass a User object, or an account id on Jira Cloud.",
                stacklevel=4,
            )
        user_obj = matches[0] if matches else users[0]
        return self._get_user_identifier(user_obj)

    # non-resource
    @translate_resource_args
    def assign_issue(
        self, issue: str | int | Issue, assignee: str | User | None
    ) -> bool:
        """Assign an issue to a user.

        Args:
            issue (str | int | Issue): the issue ID or key to assign
            assignee (str | User | None): username (hosted) or account ID (Cloud) of the user to assign,
              or the User object itself. None will set it to unassigned. -1 will set it to Automatic.

        Returns:
            bool
        """
        url = self._get_latest_url(f"issue/{issue}/assignee")
        user_id = self._get_user_id(assignee)
        payload = {"accountId": user_id} if self._is_cloud else {"name": user_id}
        self._session.put(url, data=json.dumps(payload))
        return True

    @translate_resource_args
    def comments(
        self,
        issue: str | int | Issue,
        expand: str | None = None,
        start_at: int | None = None,
        max_results: int | None = None,
        order_by: str | None = None,
    ) -> list[Comment]:
        """Get a list of comment Resources of the issue provided.

        Args:
            issue (str | int | Issue): the issue ID or key to get the comments from
            expand (Optional[str]): extra information to fetch for each comment such as renderedBody and properties.
            start_at (Optional[int]): index of the first comment to return (page offset)
            max_results (Optional[int]): maximum number of comments to return
            order_by (Optional[str]): order of the comments to return; should be 'created', '+created' or '-created'.

        Returns:
            List[Comment]
        """
        params = {}
        if expand is not None:
            params["expand"] = expand
        if start_at is not None:
            params["startAt"] = str(start_at)
        if max_results is not None:
            params["maxResults"] = str(max_results)
        if order_by is not None:
            params["orderBy"] = order_by
        r_json = self._get_json(f"issue/{issue}/comment", params=params)

        comments = [
            Comment(self._options, self._session, raw_comment_json)
            for raw_comment_json in r_json["comments"]
        ]
        return comments

    @translate_resource_args
    def comment(
        self, issue: str | int | Issue, comment: str | int, expand: str | None = None
    ) -> Comment:
        """Get a comment Resource from the server for the specified ID.

        Args:
            issue (str | int | Issue): the issue ID or key to get the comment from
            comment (str | int): ID of the comment to get
            expand (Optional[str]): extra information to fetch for each comment such as renderedBody and properties.

        Returns:
            Comment
        """
        return self._find_for_resource(Comment, (issue, comment), expand=expand)

    @translate_resource_args
    def add_comment(
        self,
        issue: str | int | Issue,
        body: str,
        visibility: dict[str, str] | None = None,
        is_internal: bool = False,
    ) -> Comment:
        """Add a comment from the current authenticated user on the specified issue and return a Resource for it.

        Args:
            issue (Union[str, int, jira.resources.Issue]): ID or key of the issue to add the comment to
            body (str): Text of the comment to add
            visibility (Optional[Dict[str, str]]): a dict containing two entries: "type" and "value".
              "type" is 'role' (or 'group' if the Jira server has configured comment visibility for groups)
              "value" is the name of the role (or group) to which viewing of this comment will be restricted.
            is_internal (bool): True marks the comment as 'Internal' in Jira Service Desk (Default: ``False``)

        Returns:
            Comment: the created comment
        """
        data: dict[str, Any] = {"body": body}

        if is_internal:
            data["properties"] = [
                {"key": "sd.public.comment", "value": {"internal": is_internal}}
            ]
        if visibility is not None:
            data["visibility"] = visibility

        url = self._get_url("issue/" + str(issue) + "/comment")
        r = self._session.post(url, data=json.dumps(data))

        return Comment(self._options, self._session, raw=json_loads(r))

    # Comment properties

    @translate_resource_args
    def comment_properties(self, comment: str | int) -> list[CommentProperty]:
        """Get a list of comment property Resources from the server for a comment.

        Args:
            comment (str | int): ID of the comment to get properties from

        Returns:
            List[CommentProperty]
        """
        r_json = self._get_json(f"comment/{comment}/properties")
        properties = [
            self.comment_property(comment, key["key"]) for key in r_json["keys"]
        ]
        return properties

    @translate_resource_args
    def comment_property(self, comment: str | int, key: str) -> CommentProperty:
        """Get a specific comment property Resource from the server.

        Args:
            comment (str | int): ID of the comment to get the property from
            key (str): Key of the property to get

        Returns:
            CommentProperty
        """
        return self._find_for_resource(CommentProperty, (comment, key))

    @translate_resource_args
    def add_comment_property(self, comment: str | int, key: str, data: Any) -> Response:
        """Add or update a specific comment property Resource.

        Args:
            comment (str | int): ID of the comment to set the property to
            key (str): Key of the property to set
            data: The data to set for the property

        Returns:
            Response
        """
        url = self._get_url(f"comment/{comment}/properties/{key}")
        return self._session.put(url, data=json.dumps(data))

    # non-resource
    @translate_resource_args
    def editmeta(self, issue: str | int | Issue) -> dict[str, Any]:
        """Get the edit metadata for an issue.

        Args:
            issue (str | int | Issue): the issue to get metadata for

        Returns:
            Dict[str, Dict[str, Dict[str, Any]]]
        """
        return self._get_json("issue/" + str(issue) + "/editmeta")

    @translate_resource_args
    def remote_links(self, issue: str | int | Issue) -> list[RemoteLink]:
        """Get a list of remote link Resources from an issue.

        Args:
            issue (str | int | Issue): the issue to get remote links from

        Returns:
            List[RemoteLink]
        """
        r_json = self._get_json("issue/" + str(issue) + "/remotelink")
        remote_links = [
            RemoteLink(self._options, self._session, raw_remotelink_json)
            for raw_remotelink_json in r_json
        ]
        return remote_links

    @translate_resource_args
    def remote_link(self, issue: str | int | Issue, id: str | int) -> RemoteLink:
        """Get a remote link Resource from the server.

        Args:
            issue (str | int | Issue): the issue holding the remote link
            id (str | int): ID of the remote link

        Returns:
            RemoteLink
        """
        return self._find_for_resource(RemoteLink, (issue, id))

    # removed the @translate_resource_args because it prevents us from finding
    # information for building a proper link
    def add_remote_link(
        self,
        issue: str,
        destination: Issue | dict[str, Any],
        globalId: str | None = None,
        application: dict[str, Any] | None = None,
        relationship: str | None = None,
    ) -> RemoteLink:
        """Add a remote link from an issue to an external application and returns a remote link Resource for it.

        ``destination`` should be a dict containing at least ``url`` to the linked external URL and ``title`` to display for the link inside Jira.

        For definitions of the allowable fields for ``destination`` and the keyword arguments ``globalId``, ``application`` and ``relationship``,
        see https://developer.atlassian.com/display/JIRADEV/JIRA+REST+API+for+Remote+Issue+Links.

        Args:
            issue (str): the issue to add the remote link to
            destination (Union[Issue, Dict[str, Any]]): the link details to add (see the above link for details)
            globalId (Optional[str]): unique ID for the link (see the above link for details)
            application (Optional[Dict[str,Any]]): application information for the link (see the above link for details)
            relationship (Optional[str]): relationship description for the link (see the above link for details)

        Returns:
            RemoteLink: the added remote link
        """
        try:
            applicationlinks: list[dict] = self.applicationlinks()
        except JIRAError as e:
            applicationlinks = []
            # In many (if not most) configurations, non-admin users are not allowed to
            # list applicationlinks;
            # if we aren't allowed let's let people try to add remote links anyway,
            # we just won't be able to be quite as helpful.
            warnings.warn(
                "Unable to gather applicationlinks; you will not be able "
                f"to add links to remote issues: ({e.status_code}) {e.text}",
                Warning,
            )

        data: dict[str, Any] = {}
        if isinstance(destination, Issue) and destination.raw:
            data["object"] = {"title": str(destination), "url": destination.permalink()}
            for x in applicationlinks:
                if x["application"]["displayUrl"] == destination._options["server"]:
                    data["globalId"] = "appId={}&issueId={}".format(
                        x["application"]["id"],
                        destination.raw["id"],
                    )
                    data["application"] = {
                        "name": x["application"]["name"],
                        "type": "com.atlassian.jira",
                    }
                    break
            if "globalId" not in data:
                raise NotImplementedError("Unable to identify the issue to link to.")
        else:
            if globalId is not None:
                data["globalId"] = globalId
            if application is not None:
                data["application"] = application
            data["object"] = destination

        if relationship is not None:
            data["relationship"] = relationship

        # check if the link comes from one of the configured application links
        if isinstance(destination, Issue) and destination.raw:
            for x in applicationlinks:
                if x["application"]["displayUrl"] == self.server_url:
                    data["globalId"] = "appId={}&issueId={}".format(
                        x["application"]["id"],
                        destination.raw["id"],  # .raw only present on Issue
                    )
                    data["application"] = {
                        "name": x["application"]["name"],
                        "type": "com.atlassian.jira",
                    }
                    break

        url = self._get_url("issue/" + str(issue) + "/remotelink")
        r = self._session.post(url, data=json.dumps(data))

        remote_link = RemoteLink(self._options, self._session, raw=json_loads(r))
        return remote_link

    def add_simple_link(self, issue: str, object: dict[str, Any]) -> RemoteLink:
        """Add a simple remote link from an issue to web resource.

        This avoids the admin access problems from add_remote_link by just using a simple object and presuming all fields are correct
        and not requiring more complex ``application`` data.

        ``object`` should be a dict containing at least ``url`` to the linked external URL and ``title`` to display for the link inside Jira

        For definitions of the allowable fields for ``object`` ,
        see https://developer.atlassian.com/display/JIRADEV/JIRA+REST+API+for+Remote+Issue+Links.

        Args:
            issue (str): the issue to add the remote link to
            object (Dict[str,Any]): the dictionary used to create remotelink data

        Returns:
            RemoteLink
        """
        data = {"object": object}
        url = self._get_url("issue/" + str(issue) + "/remotelink")
        r = self._session.post(url, data=json.dumps(data))

        simple_link = RemoteLink(self._options, self._session, raw=json_loads(r))
        return simple_link

    # non-resource
    @translate_resource_args
    def transitions(
        self,
        issue: str | int | Issue,
        id: str | int | None = None,
        expand: str | None = None,
    ) -> list[dict[str, Any]]:
        """Get a list of the transitions available on the specified issue to the current user.

        Args:
            issue (Union[str, int, jira.resources.Issue]): ID or key of the issue to get the transitions from
            id (str | int | None): if present, get only the transition matching this ID
            expand (Optional): extra information to fetch inside each transition

        Returns:
            Any: json of response
        """
        params = {}
        if id is not None:
            params["transitionId"] = id
        if expand is not None:
            params["expand"] = expand
        return self._get_json("issue/" + str(issue) + "/transitions", params=params)[
            "transitions"
        ]

    def find_transitionid_by_name(
        self, issue: str | int | Issue, transition_name: str
    ) -> str | None:
        """Get a transitionid available on the specified issue to the current user.

        Look at https://developer.atlassian.com/static/rest/jira/6.1.html#d2e1074 for json reference

        Args:
            issue (Union[str, int, jira.resources.Issue]): ID or key of the issue to get the transitions from
            transition_name (str): name of transition we are looking for

        Returns:
            Optional[str]: returns the id is found None when it's not
        """
        transitions_json = self.transitions(issue)
        id: str | None = None

        for transition in transitions_json:
            if transition["name"].lower() == transition_name.lower():
                id = transition["id"]
                break
        return id

    @translate_resource_args
    def transition_issue(
        self,
        issue: str | int | Issue,
        transition: str | int,
        fields: dict[str, Any] | None = None,
        comment: str | None = None,
        worklog: str | None = None,
        **fieldargs: Any,
    ) -> dict[str, Any]:
        """Perform a transition on an issue.

        Each keyword argument (other than the predefined ones) is treated as a field name and the argument's value is treated as the intended value for that field -- if the fields argument is used,
        all other keyword arguments will be ignored. Field values will be set on the issue as part of the transition process.

        Args:
            issue (Union[str, int, jira.resources.Issue]): ID or key of the issue to perform the transition on
            transition (str | int): ID or name of the transition to perform
            fields (Optional[Dict[str,Any]]): a dict containing field names and the values to use.
            comment (Optional[str]): String to add as comment to the issue when performing the transition.
            worklog (Optional[str]): String to add as time spent on the issue when performing the transition.
            **fieldargs: If present, all other keyword arguments will be ignored
        """
        transitionId: int | str | None = None

        try:
            transitionId = int(transition)
        except Exception:
            # cannot cast to int, so try to find transitionId by name
            transitionId = self.find_transitionid_by_name(issue, str(transition))
            if transitionId is None:
                raise JIRAError(f"Invalid transition name. {transition}")

        data: dict[str, Any] = {"transition": {"id": transitionId}}
        update_dict: dict[str, Any] = {}
        if comment:
            update_dict["comment"] = [{"add": {"body": comment}}]
        if worklog:
            update_dict["worklog"] = [{"add": {"timeSpent": worklog}}]
        if comment or worklog:
            data["update"] = update_dict
        if fields is not None:
            data["fields"] = fields
        else:
            fields_dict = {}
            for field in fieldargs:
                fields_dict[field] = fieldargs[field]
            data["fields"] = fields_dict

        url = self._get_url("issue/" + str(issue) + "/transitions")
        r = self._session.post(url, data=json.dumps(data))
        try:
            r_json = json_loads(r)
        except ValueError as e:
            self.log.error(f"{e}\n{r.text}")
            raise e
        return r_json

    @translate_resource_args
    def votes(self, issue: str | int | Issue) -> Votes:
        """Get a votes Resource from the server.

        Args:
            issue (str | int | Issue): ID or key of the issue to get the votes for
        Returns:
            Votes
        """
        return self._find_for_resource(Votes, issue)

    @translate_resource_args
    def project_issue_security_level_scheme(
        self, project: str | int | Project
    ) -> IssueSecurityLevelScheme:
        """Get a IssueSecurityLevelScheme Resource from the server.

        Args:
            project (str | int | Project): ID or key of the project to get the IssueSecurityLevelScheme for

        Returns:
            IssueSecurityLevelScheme: The issue security level scheme
        """
        return self._find_for_resource(IssueSecurityLevelScheme, project)

    @translate_resource_args
    def project_notification_scheme(
        self, project: str | int | Project
    ) -> NotificationScheme:
        """Get a NotificationScheme Resource from the server.

        Args:
            project (str | int | Project): ID or key of the project to get the NotificationScheme for

        Returns:
            NotificationScheme: The notification scheme
        """
        return self._find_for_resource(NotificationScheme, project)

    @translate_resource_args
    def project_permissionscheme(
        self, project: str | int | Project
    ) -> PermissionScheme:
        """Get a PermissionScheme Resource from the server.

        Args:
            project (str | int | Project): ID or key of the project to get the permissionscheme for

        Returns:
            PermissionScheme: The permission scheme
        """
        return self._find_for_resource(PermissionScheme, project)

    @translate_resource_args
    def project_priority_scheme(self, project: str | int | Project) -> PriorityScheme:
        """Get a PriorityScheme Resource from the server.

        Args:
            project (str | int | Project): ID or key of the project to get the PriorityScheme for

        Returns:
            PriorityScheme: The priority scheme
        """
        return self._find_for_resource(PriorityScheme, project)

    @translate_resource_args
    def project_workflow_scheme(self, project: str | int | Project) -> WorkflowScheme:
        """Get a WorkflowScheme Resource from the server.

        Args:
            project (str | int | Project): ID or key of the project to get the WorkflowScheme for

        Returns:
            WorkflowScheme: The workflow scheme
        """
        return self._find_for_resource(WorkflowScheme, project)

    @translate_resource_args
    def add_vote(self, issue: str | int | Issue) -> Response:
        """Register a vote for the current authenticated user on an issue.

        Args:
            issue (str | int | Issue): ID or key of the issue to vote on

        Returns:
            Response
        """
        url = self._get_url("issue/" + str(issue) + "/votes")
        return self._session.post(url)

    @translate_resource_args
    def remove_vote(self, issue: str | int | Issue) -> None:
        """Remove the current authenticated user's vote from an issue.

        Args:
            issue (str | int | Issue): ID or key of the issue to remove vote on
        """
        url = self._get_url("issue/" + str(issue) + "/votes")
        self._session.delete(url)

    @translate_resource_args
    def watchers(self, issue: str | int | Issue) -> Watchers:
        """Get a watchers Resource from the server for an issue.

        Args:
            issue (str | int | Issue): ID or key of the issue to get the watchers for

        Returns:
            Watchers
        """
        return self._find_for_resource(Watchers, issue)

    @translate_resource_args
    def add_watcher(self, issue: str | int | Issue, watcher: str | User) -> Response:
        """Add a user to an issue's watchers list.

        Args:
            issue (str | int | Issue): ID or key of the issue affected
            watcher (str | User): username (hosted) or account ID (Cloud) of the user to add to the watchers
              list, or the User object itself.

        Returns:
            Response
        """
        url = self._get_url("issue/" + str(issue) + "/watchers")
        watcher_id = self._get_user_id(watcher)
        return self._session.post(url, data=json.dumps(watcher_id))

    @translate_resource_args
    def remove_watcher(self, issue: str | int | Issue, watcher: str | User) -> Response:
        """Remove a user from an issue's watch list.

        Args:
            issue (str | int | Issue): ID or key of the issue affected
            watcher (str | User): username (hosted) or account ID (Cloud) of the user to remove from the
              watchers list, or the User object itself.

        Returns:
            Response
        """
        url = self._get_url("issue/" + str(issue) + "/watchers")
        # https://docs.atlassian.com/software/jira/docs/api/REST/8.13.6/#api/2/issue-removeWatcher
        user_id = self._get_user_id(watcher)
        payload = {"accountId": user_id} if self._is_cloud else {"username": user_id}
        result = self._session.delete(url, params=payload)
        return result

    @translate_resource_args
    def worklogs(
        self, issue: str | int | Issue, expand: str | None = None
    ) -> list[Worklog]:
        """Get a list of worklog Resources from the server for an issue.

        Args:
            issue (str | int | Issue): ID or key of the issue to get worklogs from
            expand (Optional[str]): extra information to fetch inside each resource
        Returns:
            List[Worklog]
        """
        params = {}
        if expand:
            params["expand"] = expand
        r_json = self._get_json("issue/" + str(issue) + "/worklog", params=params)
        worklogs = [
            Worklog(self._options, self._session, raw_worklog_json)
            for raw_worklog_json in r_json["worklogs"]
        ]
        return worklogs

    @translate_resource_args
    def worklog(
        self, issue: str | int | Issue, id: str | int, expand: str | None = None
    ) -> Worklog:
        """Get a specific worklog Resource from the server.

        Args:
            issue (str | int | Issue): ID or key of the issue to get the worklog from
            id (str | int): ID of the worklog to get
            expand (Optional[str]): extra information to fetch inside each resource

        Returns:
            Worklog
        """
        return self._find_for_resource(Worklog, (issue, id), expand=expand)

    @translate_resource_args
    def add_worklog(
        self,
        issue: str | int | Issue,
        timeSpent: str | None = None,
        timeSpentSeconds: int | str | None = None,
        adjustEstimate: str | None = None,
        newEstimate: str | None = None,
        reduceBy: str | None = None,
        comment: str | None = None,
        started: datetime.datetime | None = None,
        user: str | None = None,
        visibility: dict[str, Any] | None = None,
        notify: bool = True,
        properties: list[dict[str, Any]] | None = None,
    ) -> Worklog:
        """Add a new worklog entry on an issue and return a Resource for it.

        Args:
            issue (str | int | Issue): the issue to add the worklog to
            timeSpent (Optional[str]): a worklog entry with this amount of time spent, e.g. "2d"
            timeSpentSeconds (int | str | None): a worklog entry with this amount of time spent in seconds
            adjustEstimate (Optional[str]):  allows the user to provide specific instructions to update the remaining time estimate of the issue.
              The value can either be ``new``, ``leave``, ``manual`` or ``auto`` (default).
            newEstimate (Optional[str]): the new value for the remaining estimate field. e.g. "2d"
            reduceBy (Optional[str]): the amount to reduce the remaining estimate by e.g. "2d"
            comment (Optional[str]): optional worklog comment
            started (Optional[datetime.datetime]): Moment when the work is logged, if not specified will default to now
            user (Optional[str]): the user ID or name to use for this worklog
            visibility (Optional[Dict[str,Any]]): Details about any restrictions in the visibility of the worklog.
                Example of visibility options when creating or updating a worklog.
                ``{ "type": "group", "value": "<string>", "identifier": "<string>"}``
            notify (bool): Whether to email users watching the issue about the new worklog.
              Jira Cloud honours this. Jira Server/DC does not document the parameter; it accepts
              and ignores it. (Default: ``True``)
            properties (list[dict[str, Any]] | None): Entity properties to store on the worklog,
              each as ``{"key": "<string>", "value": <any JSON>}``. Jira Cloud only: Server and
              Data Center worklogs have no properties field, so there the argument is left out
              with a warning and the rest of the worklog is still added.

        Returns:
            Worklog
        """
        params = {}
        if adjustEstimate is not None:
            params["adjustEstimate"] = adjustEstimate
        if newEstimate is not None:
            params["newEstimate"] = newEstimate
        if reduceBy is not None:
            params["reduceBy"] = reduceBy
        if not notify:
            params["notifyUsers"] = "false"

        data: dict[str, Any] = {}
        if timeSpent is not None:
            data["timeSpent"] = timeSpent
        if timeSpentSeconds is not None:
            data["timeSpentSeconds"] = timeSpentSeconds
        if comment is not None:
            data["comment"] = comment
        elif user:
            # we log user inside comment as it doesn't always work
            data["comment"] = user

        if visibility is not None:
            data["visibility"] = visibility
        if properties is not None and self._is_cloud:
            data["properties"] = properties
        elif properties is not None:
            # Cloud's worklog has properties. The Server and DC worklog schema for
            # addWorklog does not, up to the 11.x reference, and Jira answers HTTP 400:
            # https://developer.atlassian.com/cloud/jira/platform/rest/v2/api-group-issue-worklogs/#api-rest-api-2-issue-issueidorkey-worklog-post
            # https://developer.atlassian.com/server/jira/platform/rest/v11000/api-group-issue/
            warnings.warn(
                "add_worklog() did not send the 'properties' argument: Jira Server and"
                " Data Center worklogs have no properties field.",
                stacklevel=3,
            )
        if started is not None:
            # based on REST Browser it needs: "2014-06-03T08:21:01.273+0000"
            if started.tzinfo is None:
                data["started"] = started.strftime("%Y-%m-%dT%H:%M:%S.000+0000")
            else:
                data["started"] = started.strftime("%Y-%m-%dT%H:%M:%S.000%z")
        if user is not None:
            data["author"] = {
                "name": user,
                "self": self.JIRA_BASE_URL + "/rest/api/latest/user?username=" + user,
                "displayName": user,
                "active": False,
            }
            data["updateAuthor"] = data["author"]
        # report bug to Atlassian: author and updateAuthor parameters are ignored.
        url = self._get_url(f"issue/{issue}/worklog")
        r = self._session.post(url, params=params, data=json.dumps(data))

        return Worklog(self._options, self._session, json_loads(r))

    # Issue properties

    @translate_resource_args
    def issue_properties(self, issue: str | int | Issue) -> list[IssueProperty]:
        """Get a list of issue property Resource from the server for an issue.

        Args:
            issue (str | int | Issue): ID or key of the issue to get properties from

        Returns:
            List[IssueProperty]
        """
        r_json = self._get_json(f"issue/{issue}/properties")
        properties = [self.issue_property(issue, key["key"]) for key in r_json["keys"]]
        return properties

    @translate_resource_args
    def issue_property(self, issue: str | int | Issue, key: str) -> IssueProperty:
        """Get a specific issue property Resource from the server.

        Args:
            issue (str | int | Issue): ID or key of the issue to get the property from
            key (str): Key of the property to get
        Returns:
            IssueProperty
        """
        return self._find_for_resource(IssueProperty, (issue, key))

    @translate_resource_args
    def add_issue_property(
        self, issue: str | int | Issue, key: str, data: Any
    ) -> Response:
        """Add or update a specific issue property Resource.

        Args:
            issue (str | int | Issue): ID or key of the issue to set the property to
            key (str): Key of the property to set
            data: The data to set for the property
        Returns:
            Response
        """
        url = self._get_url(f"issue/{issue}/properties/{key}")
        return self._session.put(url, data=json.dumps(data))

    # Issue links

    @translate_resource_args
    def create_issue_link(
        self,
        type: str | IssueLinkType,
        inwardIssue: str | Issue,
        outwardIssue: str | Issue,
        comment: dict[str, Any] | None = None,
    ) -> Response:
        """Create a link between two issues.

        Args:
            type (Union[str,IssueLinkType]): the type of link to create
            inwardIssue: the issue to link from
            outwardIssue: the issue to link to
            comment (Optional[Dict[str, Any]]):  a comment to add to the issues with the link. Should be a dict containing ``body`` and
              ``visibility`` fields: ``body`` being the text of the comment and ``visibility`` being a dict containing two entries:
              ``type`` and ``value``. ``type`` is ``role`` (or ``group`` if the Jira server has configured comment visibility for groups)
              and ``value`` is the name of the role (or group) to which viewing of this comment will be restricted.

        Returns:
            Response
        """
        # let's see if we have the right issue link 'type' and fix it if needed
        issue_link_types = self.issue_link_types()

        if isinstance(type, str):
            # A name match wins over inward/outward text, which another type's
            # name can duplicate.
            link_type = next((lt for lt in issue_link_types if lt.name == type), None)
            if link_type is None:
                for lt in issue_link_types:
                    if lt.outward == type:
                        link_type = lt
                        break
                    if lt.inward == type:
                        link_type = lt
                        inwardIssue, outwardIssue = outwardIssue, inwardIssue
                        break
            if link_type is None:
                self.log.warning(
                    f"Warning: Specified issue link type {type} is not present in the list of link types"
                )
                link_type = IssueLinkType(self._options, self._session, {"name": type})
            type = link_type
        elif not isinstance(type, IssueLinkType):
            raise TypeError("The specified issue link type is not valid")
        elif type not in issue_link_types:
            self.log.warning(
                "Warning: Specified issue link type is not present in the list of link types"
            )

        data = {
            "type": type.raw,
            "inwardIssue": {"key": str(inwardIssue)},
            "outwardIssue": {"key": str(outwardIssue)},
            "comment": comment,
        }
        url = self._get_url("issueLink")
        return self._session.post(url, data=json.dumps(data))

    def delete_issue_link(self, id: str | int) -> Response:
        """Delete a link between two issues.

        Args:
            id (str | int): ID of the issue link to delete
        """
        url = self._get_url(f"issueLink/{id}")
        return self._session.delete(url)

    def issue_link(self, id: str | int) -> IssueLink:
        """Get an issue link Resource from the server.

        Args:
            id (str | int): ID of the issue link to get

        Returns:
            IssueLink
        """
        return self._find_for_resource(IssueLink, id)

    # Issue link types

    def issue_link_types(self, force: bool = False) -> list[IssueLinkType]:
        """Get a list of issue link type Resources from the server.

        Args:
            force (bool): True forces an update of the cached IssueLinkTypes. (Default: ``False``)

        Returns:
            List[IssueLinkType]
        """
        if not hasattr(self, "self._cached_issue_link_types") or force:
            r_json = self._get_json("issueLinkType")
            self._cached_issue_link_types = [
                IssueLinkType(self._options, self._session, raw_link_json)
                for raw_link_json in r_json["issueLinkTypes"]
            ]
        return self._cached_issue_link_types

    def issue_link_type(self, id: str | int) -> IssueLinkType:
        """Get an issue link type Resource from the server.

        Args:
            id (str | int): ID of the issue link type to get

        Returns:
            IssueLinkType
        """
        return self._find_for_resource(IssueLinkType, id)

    # Issue types

    def issue_types(self) -> list[IssueType]:
        """Get a list of issue type Resources from the server.

        Returns:
            List[IssueType]
        """
        r_json = self._get_json("issuetype")
        issue_types = [
            IssueType(self._options, self._session, raw_type_json)
            for raw_type_json in r_json
        ]
        return issue_types

    def project_issue_types(
        self,
        project: str,
        startAt: int = 0,
        maxResults: int | Literal[False] = 50,
    ) -> ResultList[IssueType]:
        """Get a list of issue type Resources available in a given project from the server.

        Available on Jira Cloud and on Jira Server / DC 8.4+, where it replaced the more general purpose API 'createmeta'.
        For details see: https://confluence.atlassian.com/jiracore/createmeta-rest-endpoint-to-be-removed-975040986.html

        Args:
            project (str): ID or key of the project to query issue types from.
            startAt (int): Index of first issue type to return. (Default: ``0``)
            maxResults (int): Maximum number of issue types to return. (Default: ``50``)

        Returns:
            ResultList[IssueType]
        """
        self._check_createmeta_issuetypes()
        issue_types = self._fetch_pages(
            IssueType,
            "issueTypes" if self._is_cloud else "values",
            f"issue/createmeta/{project}/issuetypes",
            startAt=startAt,
            maxResults=maxResults,
        )
        return issue_types

    def project_issue_fields(
        self,
        project: str,
        issue_type: str,
        startAt: int = 0,
        maxResults: int | Literal[False] = 50,
    ) -> ResultList[Field]:
        """Get a list of field type Resources available for a project and issue type from the server.

        Available on Jira Cloud and on Jira Server / DC 8.4+, where it replaced the more general purpose API 'createmeta'.
        For details see: https://confluence.atlassian.com/jiracore/createmeta-rest-endpoint-to-be-removed-975040986.html

        Args:
            project (str): ID or key of the project to query field types from.
            issue_type (str): ID of the issue type to query field types from.
            startAt (int): Index of first issue type to return. (Default: ``0``)
            maxResults (int): Maximum number of issue types to return. (Default: ``50``)

        Returns:
            ResultList[Field]
        """
        self._check_createmeta_issuetypes()
        fields = self._fetch_pages(
            Field,
            "fields" if self._is_cloud else "values",
            f"issue/createmeta/{project}/issuetypes/{issue_type}",
            startAt=startAt,
            maxResults=maxResults,
        )
        return fields

    def issue_type(self, id: str | int) -> IssueType:
        """Get an issue type Resource from the server.

        Args:
            id (str | int): ID of the issue type to get

        Returns:
            IssueType
        """
        return self._find_for_resource(IssueType, id)

    def issue_type_by_name(self, name: str, project: str | None = None) -> IssueType:
        """Get issue type by name.

        Args:
            name (str): Name of the issue type
            project (str): Key or ID of the project. If set, only issue types available for that project will be looked up.

        Returns:
            IssueType
        """
        if project:
            issue_types = self.project(project, expand="issueTypes").issueTypes
        else:
            issue_types = self.issue_types()

        matching_issue_types = [it for it in issue_types if it.name == name]
        if len(matching_issue_types) == 1:
            return matching_issue_types[0]
        elif len(matching_issue_types) == 0:
            raise KeyError(f"Issue type '{name}' is unknown.")
        else:
            raise KeyError(f"Issue type '{name}' appears more than once.")

    def request_types(self, service_desk: ServiceDesk) -> list[RequestType]:
        """Returns request types supported by a service desk instance.

        Args:
            service_desk (ServiceDesk): The service desk instance.

        Returns:
            List[RequestType]
        """
        if hasattr(service_desk, "id"):
            service_desk = service_desk.id
        url = (
            self.server_url
            + f"/rest/servicedeskapi/servicedesk/{service_desk}/requesttype"
        )
        headers = {"X-ExperimentalApi": "opt-in"}
        r_json = json_loads(self._session.get(url, headers=headers))
        request_types = [
            RequestType(self._options, self._session, raw_type_json)
            for raw_type_json in r_json["values"]
        ]
        return request_types

    def request_type_by_name(self, service_desk: ServiceDesk, name: str) -> RequestType:
        request_types = self.request_types(service_desk)
        try:
            request_type = [rt for rt in request_types if rt.name == name][0]
        except IndexError:
            raise KeyError(f"Request type '{name}' is unknown.")
        return request_type

    # User permissions

    # non-resource
    def my_permissions(
        self,
        projectKey: str | None = None,
        projectId: str | int | None = None,
        issueKey: str | None = None,
        issueId: str | int | None = None,
        permissions: str | None = None,
    ) -> dict[str, dict[str, dict[str, Any]]]:
        """Get a dict of all available permissions on the server.

        ``permissions`` is a comma-separated value list of permission keys that is
        required in Jira Cloud. For possible and allowable permission values, see
        https://developer.atlassian.com/cloud/jira/platform/rest/v3/api-group-permission-schemes/#built-in-permissions

        Args:
            projectKey (Optional[str]): limit returned permissions to the specified project
            projectId (str | int | None): limit returned permissions to the specified project
            issueKey (Optional[str]): limit returned permissions to the specified issue
            issueId (str | int | None): limit returned permissions to the specified issue
            permissions (Optional[str]): limit returned permissions to the specified csv permission keys (cloud required field)

        Returns:
            Dict[str, Dict[str, Dict[str, str]]]
        """
        params: dict[str, str | int] = {}
        if projectKey is not None:
            params["projectKey"] = projectKey
        if projectId is not None:
            params["projectId"] = projectId
        if issueKey is not None:
            params["issueKey"] = issueKey
        if issueId is not None:
            params["issueId"] = issueId
        if permissions is not None:
            params["permissions"] = permissions

        return self._get_json("mypermissions", params=params)

    # Priorities

    def priorities(self) -> list[Priority]:
        """Get a list of priority Resources from the server.

        Returns:
            List[Priority]
        """
        r_json = self._get_json("priority")
        priorities = [
            Priority(self._options, self._session, raw_priority_json)
            for raw_priority_json in r_json
        ]
        return priorities

    def priority(self, id: str | int) -> Priority:
        """Get a priority Resource from the server.

        Args:
            id (str | int): ID of the priority to get

        Returns:
            Priority
        """
        return self._find_for_resource(Priority, id)

    # Projects

    def projects(self, expand: str | None = None) -> list[Project]:
        """Get a list of project Resources from the server visible to the current authenticated user.

        Args:
            expand (Optional[str]): extra information to fetch for each project such as projectKeys and description.

        Returns:
            List[Project]
        """
        params = {}
        if expand is not None:
            params["expand"] = expand
        r_json = self._get_json("project", params=params)
        projects = [
            Project(self._options, self._session, raw_project_json)
            for raw_project_json in r_json
        ]
        return projects

    def project(self, id: str | int, expand: str | None = None) -> Project:
        """Get a project Resource from the server.

        Args:
            id (str | int): ID or key of the project to get
            expand (Optional[str]): extra information to fetch for the project such as projectKeys and description.

        Returns:
            Project
        """
        return self._find_for_resource(Project, id, expand=expand)

    # non-resource
    @translate_resource_args
    def project_avatars(self, project: str | int | Project) -> dict[str, Any]:
        """Get a dict of all avatars for a project visible to the current authenticated user.

        Args:
            project (str | int | Project): ID or key of the project to get avatars for
        """
        return self._get_json(f"project/{project}/avatars")

    @translate_resource_args
    def create_temp_project_avatar(
        self,
        project: str | int | Project,
        filename: str,
        size: int,
        avatar_img: bytes,
        contentType: str | None = None,
        auto_confirm: bool = False,
    ) -> dict[str, Any]:
        """Register an image file as a project avatar.

        The avatar created is temporary and must be confirmed before it can be used.

        Avatar images are specified by a filename, size, and file object. By default, the client will attempt to autodetect the picture's content type and raises ValueError if it is not BMP, GIF, JPEG, PNG or WBMP.

        The ``contentType`` argument can be used to explicitly set the value (note that Jira will reject any type other than the well-known ones for images, e.g. ``image/jpg``, ``image/png``, etc.)

        This method returns a dict of properties that can be used to crop a subarea of a larger image for use.
        This dict should be saved and passed to :py:meth:`confirm_project_avatar` to finish the avatar creation process.
        If you want to confirm the avatar with Jira's default cropping,
        pass the 'auto_confirm' argument with a truthy value and :py:meth:`confirm_project_avatar` will be called for you before this method returns.

        Args:
            project (str | int | Project): ID or key of the project to create the avatar in
            filename (str): name of the avatar file
            size (int): size of the avatar file
            avatar_img (bytes): file-like object holding the avatar
            contentType (str): explicit specification for the avatar image's content-type
            auto_confirm (bool): True to automatically confirm the temporary avatar by calling :py:meth:`confirm_project_avatar` with the return value of this method. (Default: ``False``)

        """
        size_from_file = os.path.getsize(filename)
        if size != size_from_file:
            size = size_from_file

        params: dict[str, int | str] = {"filename": filename, "size": size}

        headers: dict[str, Any] = {"X-Atlassian-Token": "no-check"}
        if contentType is not None:
            headers["content-type"] = contentType
        else:
            # try to detect content-type, this may return None
            headers["content-type"] = self._get_mime_type(avatar_img)

        url = self._get_url(f"project/{project}/avatar/temporary")
        r = self._session.post(url, params=params, headers=headers, data=avatar_img)

        cropping_properties: dict[str, Any] = json_loads(r)
        if auto_confirm:
            return self.confirm_project_avatar(project, cropping_properties)
        else:
            return cropping_properties

    @translate_resource_args
    def confirm_project_avatar(
        self, project: str | int | Project, cropping_properties: dict[str, Any]
    ) -> dict[str, Any]:
        """Confirm the temporary avatar image previously uploaded with the specified cropping.

        After a successful registry with :py:meth:`create_temp_project_avatar`, use this method to confirm the avatar for use.
        The final avatar can be a subarea of the uploaded image, which is customized with the ``cropping_properties``:
        the return value of :py:meth:`create_temp_project_avatar` should be used for this argument.

        Args:
            project (str | int | Project): ID or key of the project to confirm the avatar in
            cropping_properties (Dict[str,Any]): a dict of cropping properties from :py:meth:`create_temp_project_avatar`
        """
        data = cropping_properties
        url = self._get_url(f"project/{project}/avatar")
        r = self._session.post(url, data=json.dumps(data))

        return json_loads(r)

    @translate_resource_args
    def set_project_avatar(self, project: str | int | Project, avatar: str) -> None:
        """Set a project's avatar.

        Args:
            project (str | int | Project): ID or key of the project to set the avatar on
            avatar (str): ID of the avatar to set
        """
        self._set_avatar(None, self._get_url(f"project/{project}/avatar"), avatar)

    @translate_resource_args
    def delete_project_avatar(
        self, project: str | int | Project, avatar: str
    ) -> Response:
        """Delete a project's avatar.

        Args:
            project (str | int | Project): ID or key of the project to delete the avatar from
            avatar (str): ID of the avatar to delete

        Returns:
            Response
        """
        url = self._get_url(f"project/{project}/avatar/{avatar}")
        return self._session.delete(url)

    @translate_resource_args
    def project_components(self, project: str | int | Project) -> list[Component]:
        """Get a list of component Resources present on a project.

        Args:
            project (str | int | Project): ID or key of the project to get components from

        Returns:
            List[Component]
        """
        r_json = self._get_json(f"project/{project}/components")
        components = [
            Component(self._options, self._session, raw_comp_json)
            for raw_comp_json in r_json
        ]
        return components

    @translate_resource_args
    def project_securitylevels(
        self, project: str | int | Project
    ) -> list[SecurityLevel]:
        """Get a list of securitylevel Resources for the current user on a project.

        Args:
            project (str | int | Project): ID or key of the project to get securitylevels of

        Returns:
            List[SecurityLevel]
        """
        r_json = self._get_json(f"project/{project}/securitylevel")
        security_levels = [
            SecurityLevel(self._options, self._session, raw_securitylevel_json)
            for raw_securitylevel_json in r_json["levels"]
        ]
        return security_levels

    @translate_resource_args
    def project_versions(self, project: str | int | Project) -> list[Version]:
        """Get a list of version Resources present on a project.

        Args:
            project (str | int | Project): ID or key of the project to get versions from

        Returns:
            List[Version]
        """
        r_json = self._get_json(f"project/{project}/versions")
        versions = [
            Version(self._options, self._session, raw_ver_json)
            for raw_ver_json in r_json
        ]
        return versions

    @translate_resource_args
    def get_project_version_by_name(
        self, project: str | int | Project, version_name: str
    ) -> Version | None:
        """Get a version Resource by its name present on a project.

        Args:
            project (str | int | Project): ID or key of the project to get versions from
            version_name (str): name of the version to search for

        Returns:
            Optional[Version]
        """
        versions: list[Version] = self.project_versions(project)
        for version in versions:
            if version.name == version_name:
                return version
        return None

    @translate_resource_args
    def rename_version(
        self, project: str | int | Project, old_name: str, new_name: str
    ) -> None:
        """Rename a version Resource on a project.

        Args:
            project (str | int | Project): ID or key of the project to get versions from
            old_name (str): old name of the version to rename
            new_name (str): new name of the version to rename
        """
        version = self.get_project_version_by_name(project, old_name)
        if version:
            version.update(name=new_name)

    # non-resource
    @translate_resource_args
    def project_roles(self, project: str | int | Project) -> dict[str, dict[str, str]]:
        """Get a dict of role names to resource locations for a project.

        Args:
            project (str | int | Project): ID or key of the project to get roles from

        Returns:
            Dict[str, Dict[str, str]]
        """
        path = f"project/{project}/role"
        _rolesdict: dict[str, str] = self._get_json(path)
        rolesdict: dict[str, dict[str, str]] = {}

        for k, v in _rolesdict.items():
            tmp: dict[str, str] = {}
            tmp["id"] = v.split("/")[-1]
            tmp["url"] = v
            rolesdict[k] = tmp
        return rolesdict
        # TODO(ssbarnea): return a list of Roles()

    @translate_resource_args
    def project_role(self, project: str | int | Project, id: int | str) -> Role:
        """Get a role Resource.

        Args:
            project (str | int | Project): ID or key of the project to get the role from
            id (int | str): ID of the role to get

        Returns:
            Role
        """
        if isinstance(id, Number):
            id = f"{id}"
        return self._find_for_resource(Role, (project, id))

    # Resolutions

    def resolutions(self) -> list[Resolution]:
        """Get a list of resolution Resources from the server.

        Returns:
            List[Resolution]
        """
        r_json = self._get_json("resolution")
        resolutions = [
            Resolution(self._options, self._session, raw_res_json)
            for raw_res_json in r_json
        ]
        return resolutions

    def resolution(self, id: str | int) -> Resolution:
        """Get a resolution Resource from the server.

        Args:
            id (str | int): ID of the resolution to get

        Returns:
            Resolution
        """
        return self._find_for_resource(Resolution, id)

    # Search

    @overload
    def search_issues(
        self,
        jql_str: str,
        startAt: int = 0,
        maxResults: int | Literal[False] = 50,
        validate_query: bool = True,
        fields: str | list[str] | None = "*all",
        expand: str | None = None,
        properties: str | None = None,
        *,
        json_result: Literal[False] = False,
        use_post: bool = False,
    ) -> ResultList[Issue]: ...

    @overload
    def search_issues(
        self,
        jql_str: str,
        startAt: int = 0,
        maxResults: int | Literal[False] = 50,
        validate_query: bool = True,
        fields: str | list[str] | None = "*all",
        expand: str | None = None,
        properties: str | None = None,
        *,
        json_result: Literal[True],
        use_post: bool = False,
    ) -> dict[str, Any]: ...

    def search_issues(
        self,
        jql_str: str,
        startAt: int = 0,
        maxResults: int | Literal[False] = 50,
        validate_query: bool = True,
        fields: str | list[str] | None = "*all",
        expand: str | None = None,
        properties: str | None = None,
        *,
        json_result: bool = False,
        use_post: bool = False,
    ) -> dict[str, Any] | ResultList[Issue]:
        """Get a :class:`~jira.client.ResultList` of issue Resources matching a JQL search string.

        Args:
            jql_str (str): The JQL search string.
            startAt (int): Index of the first issue to return. (Default: ``0``)
            maxResults (int): Maximum number of issues to return.
              Total number of results is available in the ``total`` attribute of the returned :class:`ResultList`.
              If maxResults evaluates to False, it will try to get all issues in batches. (Default: ``50``)
              If maxResults is larger than the page size the server allows (100 on Jira Cloud),
              the issues are fetched in multiple requests (not with ``json_result=True``).
            validate_query (bool): True to validate the query. (Default: ``True``)
            fields (Optional[Union[str, List[str]]]): comma-separated string or list of issue fields to include in the results.
              Default is to include all fields.
            expand (Optional[str]): extra information to fetch inside each resource
            properties (Optional[str]): extra properties to fetch inside each result
            json_result (bool): True to return a JSON response. When set to False a :class:`ResultList` will be returned. (Default: ``False``)
            use_post (bool): True to use POST endpoint to fetch issues.

        Returns:
            Union[Dict,ResultList]: Dict if ``json_result=True``
        """
        if isinstance(fields, str):
            fields = fields.split(",")
        elif fields is None:
            fields = ["*all"]

        if self._is_cloud:
            if startAt == 0:
                results = self.enhanced_search_issues(
                    jql_str=jql_str,
                    maxResults=maxResults,
                    fields=fields,
                    expand=expand,
                    properties=properties,
                    json_result=json_result,
                    use_post=use_post,
                )
                if results is None:
                    raise JIRAError(
                        "`enhanced_search_issues` is only available on Jira Cloud."
                    )
                return results
            else:
                raise JIRAError(
                    "The `search` API is deprecated in Jira Cloud. Use `enhanced_search_issues` method instead."
                )

        untranslate = self._translate_field_names(fields)

        search_params = {
            "jql": jql_str,
            "startAt": startAt,
            "validateQuery": validate_query,
            "fields": fields,
            "expand": expand,
            "properties": properties,
        }
        # for the POST version of this endpoint Jira
        # complains about unrecognized field "properties"
        if use_post:
            search_params.pop("properties")
        if json_result:
            search_params["maxResults"] = maxResults
            if not maxResults:
                warnings.warn(
                    "All issues cannot be fetched at once, when json_result parameter is set",
                    Warning,
                )
            r_json: dict[str, Any] = self._get_json(
                "search", params=search_params, use_post=use_post
            )
            return r_json

        issues = self._fetch_pages(
            Issue,
            "issues",
            "search",
            startAt,
            maxResults,
            search_params,
            use_post=use_post,
        )

        self._add_field_aliases(issues, untranslate)

        return issues

    @overload
    def enhanced_search_issues(
        self,
        jql_str: str,
        nextPageToken: str | None = None,
        maxResults: int = 50,
        fields: str | list[str] | None = "*all",
        expand: str | None = None,
        reconcileIssues: list[int] | None = None,
        properties: str | None = None,
        *,
        json_result: Literal[False] = False,
        use_post: bool = False,
    ) -> ResultList[Issue] | None: ...

    @overload
    def enhanced_search_issues(
        self,
        jql_str: str,
        nextPageToken: str | None = None,
        maxResults: int = 50,
        fields: str | list[str] | None = "*all",
        expand: str | None = None,
        reconcileIssues: list[int] | None = None,
        properties: str | None = None,
        *,
        json_result: Literal[True],
        use_post: bool = False,
    ) -> dict[str, Any] | None: ...

    @overload
    def enhanced_search_issues(
        self,
        jql_str: str,
        nextPageToken: str | None = None,
        maxResults: int = 50,
        fields: str | list[str] | None = "*all",
        expand: str | None = None,
        reconcileIssues: list[int] | None = None,
        properties: str | None = None,
        *,
        json_result: bool,
        use_post: bool = False,
    ) -> dict[str, Any] | ResultList[Issue] | None: ...

    @cloud_api
    def enhanced_search_issues(
        self,
        jql_str: str,
        nextPageToken: str | None = None,
        maxResults: int | Literal[False] = 50,
        fields: str | list[str] | None = "*all",
        expand: str | None = None,
        reconcileIssues: list[int] | None = None,
        properties: str | None = None,
        *,
        json_result: bool = False,
        use_post: bool = False,
    ) -> dict[str, Any] | ResultList[Issue]:
        """Get a :class:`~jira.client.ResultList` of issue Resources matching a JQL search string.

        Args:
            jql_str (str): The JQL search string.
            nextPageToken (Optional[str]): Token for paginated results.
            maxResults (int): Maximum number of issues to return.
              Total number of results is available in the ``total`` attribute of the returned :class:`ResultList`.
              If maxResults evaluates to False, it will try to get all issues in batches. (Default: ``50``)
              If maxResults is larger than the page size the server allows (100 on Jira Cloud),
              the issues are fetched in multiple requests (not with ``json_result=True``).
            fields (Optional[Union[str, List[str]]]): comma-separated string or list of issue fields to include in the results.
              Default is to include all fields If you don't require fields, set it to empty string ``''``.
            expand (Optional[str]): extra information to fetch inside each resource.
            reconcileIssues (Optional[List[int]]): List of issue IDs to reconcile.
            properties (Optional[str]): extra properties to fetch inside each result
            json_result (bool): True to return a JSON response. When set to False a :class:`ResultList` will be returned. (Default: ``False``)
            use_post (bool): True to use POST endpoint to fetch issues.

        Returns:
            Union[Dict, ResultList, None]: JSON Dict if ``json_result=True``, otherwise a `ResultList`.
              ``None`` off Jira Cloud.
        """
        if isinstance(fields, str):
            fields = fields.split(",")
        elif fields is None:
            fields = ["*all"]

        untranslate = self._translate_field_names(fields)

        search_params: dict[str, Any] = {
            "jql": jql_str,
            "fields": fields,
            "expand": expand,
            "properties": properties,
            "reconcileIssues": reconcileIssues or [],
        }
        if nextPageToken:
            search_params["nextPageToken"] = nextPageToken

        if json_result:
            if not maxResults:
                warnings.warn(
                    "All issues cannot be fetched at once, when json_result parameter is set",
                    Warning,
                )
            else:
                search_params["maxResults"] = maxResults
            r_json: dict[str, Any] = self._get_json(
                "search/jql", params=search_params, use_post=use_post
            )
            return r_json

        issues = self._fetch_pages_searchToken(
            item_type=Issue,
            items_key="issues",
            request_path="search/jql",
            maxResults=maxResults,
            params=search_params,
            use_post=use_post,
        )
        if issues is None:
            raise JIRAError(
                "Token-paged search (`search/jql`) is only available on Jira Cloud."
            )

        self._add_field_aliases(issues, untranslate)

        return issues

    @overload
    def approximate_issue_count(
        self, jql_str: str, *, json_result: Literal[False] = False
    ) -> int | None: ...

    @overload
    def approximate_issue_count(
        self, jql_str: str, *, json_result: Literal[True]
    ) -> dict[str, Any] | None: ...

    @cloud_api
    def approximate_issue_count(
        self,
        jql_str: str,
        *,
        json_result: bool = False,
    ) -> int | dict[str, Any]:
        """Get an approximate count of issues matching a JQL search string.

        Args:
            jql_str (str): The JQL search string.
            json_result (bool): If True, returns the full JSON response. Defaults to False.

        Returns:
            int | dict[str, Any] | None: The issue count if json_result is False, else the raw JSON response.
              ``None`` off Jira Cloud.
        """
        if not self._is_cloud:
            raise ValueError(
                "The 'approximate-count' API is only available for Jira Cloud."
            )

        search_params = {"jql": jql_str}

        response_json: dict[str, Any] = self._get_json(
            "search/approximate-count", params=search_params, use_post=True
        )

        if json_result:
            return response_json

        return response_json.get("count", 0)

    # Archive Issues
    def archive_issues(self, issues: Iterable[str | int | Issue]) -> dict[str, Any]:
        """Archive issues.

        Jira Cloud needs the Premium or Enterprise plan and takes up to 1000 issues per
        call. It archives what it can and reports the issues it could not in ``errors``.

        Server and Data Center have no batch call, so each issue is archived with its own
        ``PUT issue/{key}/archive`` request. That endpoint needs Jira 8.0, and Atlassian
        documents HTTP 403 from an instance without a Data Center license. The first
        issue Jira refuses raises :class:`~jira.exceptions.JIRAError`, and the issues
        archived before it stay archived.

        Args:
            issues (Iterable[str | int | Issue]): Issues to archive, as keys, ids or
              :class:`~jira.resources.Issue` objects.

        Raises:
            JIRAError: On Server and Data Center, for the first issue Jira refuses.
            NotImplementedError: On Server and Data Center older than Jira 8.0.

        Returns:
            dict[str, Any]: ``numberOfIssuesUpdated`` and ``errors``. On Cloud, ``errors``
            maps each failure reason (e.g. ``issuesNotFound``) to a dict with ``count``,
            ``issueIdsOrKeys`` and ``message``. On Server and Data Center it is empty.
        """
        return self._set_archived(issues, "archive", "archive", (8, 0, 0))

    def unarchive_issues(self, issues: Iterable[str | int | Issue]) -> dict[str, Any]:
        """Unarchive issues.

        Server and Data Center restore each issue with its own
        ``PUT issue/{key}/restore`` request, which needs Jira 8.1. Failures are handled
        as in :py:meth:`archive_issues`.

        Args:
            issues (Iterable[str | int | Issue]): Issues to unarchive, as keys, ids or
              :class:`~jira.resources.Issue` objects.

        Raises:
            JIRAError: On Server and Data Center, for the first issue Jira refuses.
            NotImplementedError: On Server and Data Center older than Jira 8.1.

        Returns:
            dict[str, Any]: Same shape as :py:meth:`archive_issues`.
        """
        return self._set_archived(issues, "unarchive", "restore", (8, 1, 0))

    def _set_archived(
        self,
        issues: Iterable[str | int | Issue],
        cloud_action: str,
        server_action: str,
        server_since: tuple[int, int, int],
    ) -> dict[str, Any]:
        keys = [
            issue.key if isinstance(issue, Issue) else str(issue) for issue in issues
        ]
        if self._is_cloud:
            # https://developer.atlassian.com/cloud/jira/platform/rest/v2/api-group-issues/#api-rest-api-2-issue-archive-put
            # https://developer.atlassian.com/cloud/jira/platform/rest/v2/api-group-issues/#api-rest-api-2-issue-unarchive-put
            url = self._get_url(f"issue/{cloud_action}")
            response = self._session.put(url, data=json.dumps({"issueIdsOrKeys": keys}))
            return json_loads(response)

        # Older Jira answers 404 for the unknown endpoint, which would read as the
        # first issue being missing. Archive first appears in the 8.0.0 reference
        # and restore in 8.1.0:
        # https://docs.atlassian.com/software/jira/docs/api/REST/8.0.0/#api/2/issue-archiveIssue
        # https://docs.atlassian.com/software/jira/docs/api/REST/8.1.0/#api/2/issue-restoreIssue
        if self._version < server_since:
            raise NotImplementedError(
                f"PUT issue/{{key}}/{server_action} needs Jira"
                f" {'.'.join(map(str, server_since[:2]))} or later,"
                f" this server is {'.'.join(map(str, self._version))}."
            )

        for key in keys:
            self._session.put(self._get_url(f"issue/{key}/{server_action}"))
        return {"numberOfIssuesUpdated": len(keys), "errors": {}}

    # Security levels
    def security_level(self, id: str | int) -> SecurityLevel:
        """Get a security level Resource.

        Args:
            id (str | int): ID of the security level to get

        Returns:
            SecurityLevel
        """
        return self._find_for_resource(SecurityLevel, id)

    # Server info

    # non-resource
    def server_info(self) -> dict[str, Any]:
        """Get a dict of server information for this Jira instance.

        Returns:
            Dict[str, Any]
        """
        retry = 0
        j = self._get_json("serverInfo")
        while not j and retry < 3:
            self.log.warning(
                "Bug https://jira.atlassian.com/browse/JRA-59676 trying again..."
            )
            retry += 1
            j = self._get_json("serverInfo")
        return j

    def myself(self) -> dict[str, Any]:
        """Get a dict of client information for this Jira instance.

        Returns:
            Dict[str, Any]
        """
        return self._get_json("myself")

    # Status

    def statuses(self) -> list[Status]:
        """Get a list of all status Resources from the server.

        Refer to :py:meth:`JIRA.issue_types_for_project` for getting statuses
        for a specific issue type within a specific project.

        Returns:
            List[Status]
        """
        r_json = self._get_json("status")
        statuses = [
            Status(self._options, self._session, raw_stat_json)
            for raw_stat_json in r_json
        ]
        return statuses

    def issue_types_for_project(self, projectIdOrKey: str) -> list[IssueType]:
        """Get a list of issue types available within the project.

        Each project has a set of valid issue types and each issue type has a set of valid statuses.
        The valid statuses for a given issue type can be extracted via: `issue_type_x.statuses`

        Returns:
            List[IssueType]
        """
        r_json = self._get_json(f"project/{projectIdOrKey}/statuses")
        issue_types = [
            IssueType(self._options, self._session, raw_stat_json)
            for raw_stat_json in r_json
        ]
        return issue_types

    def status(self, id: str | int) -> Status:
        """Get a status Resource from the server.

        Args:
            id (str | int): ID of the status resource to get

        Returns:
            Status
        """
        return self._find_for_resource(Status, id)

    # Category

    def statuscategories(self) -> list[StatusCategory]:
        """Get a list of status category Resources from the server.

        Returns:
            List[StatusCategory]
        """
        r_json = self._get_json("statuscategory")
        statuscategories = [
            StatusCategory(self._options, self._session, raw_stat_json)
            for raw_stat_json in r_json
        ]
        return statuscategories

    def statuscategory(self, id: int | str) -> StatusCategory:
        """Get a status category Resource from the server.

        Args:
            id (int | str): ID of the status category resource to get

        Returns:
            StatusCategory
        """
        return self._find_for_resource(StatusCategory, id)

    # Users

    def user(self, id: str, expand: Any | None = None) -> User:
        """Get a user Resource from the server.

        Args:
            id (str): ID of the user to get
            expand (Optional[Any]): Extra information to fetch inside each resource

        Returns:
            User
        """
        user = User(
            self._options,
            self._session,
            _query_param="accountId" if self._is_cloud else "username",
        )
        params = {}
        if expand is not None:
            params["expand"] = expand
        user.find(id, params=params)
        return user

    def search_assignable_users_for_projects(
        self,
        username: str | None = None,
        projectKeys: str | None = None,
        startAt: int = 0,
        maxResults: int = 50,
        *,
        accountId: str | None = None,
    ) -> ResultList:
        """Get a list of user Resources that match the search string and can be assigned issues for projects.

        Args:
            username (Optional[str]): A username to search for (Jira Server/Data Center)
            projectKeys (str): Comma-separated list of project keys to check for issue assignment permissions
            startAt (int): Index of the first user to return (Default: ``0``)
            maxResults (int): Maximum number of users to return. If maxResults evaluates as False, it will try to get all users in batches. (Default: ``50``)
            accountId (Optional[str]): Atlassian account ID to search for (Jira Cloud)

        Returns:
            ResultList
        """
        if projectKeys is None:
            raise TypeError("'projectKeys' is required")
        if (username is None) == (accountId is None):
            raise ValueError("Specify exactly one of 'username' or 'accountId'")

        params = {"projectKeys": projectKeys}
        if accountId is not None:
            params["accountId"] = accountId
        if username is not None:
            params["username"] = username
        return self._fetch_pages(
            User,
            None,
            "user/assignable/multiProjectSearch",
            startAt,
            maxResults,
            params,
        )

    def search_assignable_users_for_issues(
        self,
        username: str | None = None,
        project: str | None = None,
        issueKey: str | None = None,
        expand: Any | None = None,
        startAt: int = 0,
        maxResults: int = 50,
        query: str | None = None,
    ) -> ResultList[User]:
        """Get a list of user Resources that match the search string for assigning or creating issues.

        "username" query parameter is deprecated in Jira Cloud; the expected parameter now is "query", which can just be the full email again.
        But the "user" parameter is kept for backwards compatibility, i.e. Jira Server/Data Center.

        This method is intended to find users that are eligible to create issues in a project or be assigned to an existing issue.
        When searching for eligible creators, specify a project. When searching for eligible assignees, specify an issue key.

        Args:
            username (Optional[str]): A string to match usernames against
            project (Optional[str]): Filter returned users by permission in this project (expected if a result will be used to create an issue)
            issueKey (Optional[str]): Filter returned users by this issue (expected if a result will be used to edit this issue)
            expand (Optional[Any]): Extra information to fetch inside each resource
            startAt (int): Index of the first user to return (Default: ``0``)
            maxResults (int): maximum number of users to return. If maxResults evaluates as False, it will try to get all items in batches. (Default: ``50``)
            query (Optional[str]): Search term. It can just be the email.

        Returns:
            ResultList
        """
        if not username and not query:
            raise ValueError(
                "Either 'username' or 'query' arguments must be specified."
            )

        if username is not None:
            params = {"username": username}
        if query is not None:
            params = {"query": query}
        if project is not None:
            params["project"] = project
        if issueKey is not None:
            params["issueKey"] = issueKey
        if expand is not None:
            params["expand"] = expand

        return self._fetch_pages(
            User,
            None,
            "user/assignable/search",
            startAt,
            maxResults,
            params,
        )

    # non-resource
    def user_avatars(self, username: str) -> dict[str, Any]:
        """Get a dict of avatars for the specified user.

        Args:
            username (str): the username to get avatars for

        Returns:
            Dict[str, Any]
        """
        return self._get_json("user/avatars", params={"username": username})

    def create_temp_user_avatar(
        self,
        user: str,
        filename: str,
        size: int,
        avatar_img: bytes,
        contentType: Any | None = None,
        auto_confirm: bool = False,
    ) -> dict[str, Any]:
        """Register an image file as a user avatar.

        The avatar created is temporary and must be confirmed before it can be used.

        Avatar images are specified by a filename, size, and file object. By default, the client will attempt to autodetect the picture's content type and raises ValueError if it is not BMP, GIF, JPEG, PNG or WBMP.
        The ``contentType`` argument can be used to explicitly set the value
        (note that Jira will reject any type other than the well-known ones for images, e.g. ``image/jpg``, ``image/png``, etc.)

        This method returns a dict of properties that can be used to crop a subarea of a larger image for use.
        This dict should be saved and passed to :py:meth:`confirm_user_avatar` to finish the avatar creation process.
        If you want to confirm the avatar with Jira's default cropping, pass the ``auto_confirm`` argument with a truthy value and
        :py:meth:`confirm_user_avatar` will be called for you before this method returns.

        Args:
            user (str): User to register the avatar for
            filename (str): name of the avatar file
            size (int): size of the avatar file
            avatar_img (bytes): file-like object containing the avatar
            contentType (Optional[Any]): explicit specification for the avatar image's content-type
            auto_confirm (bool): True to automatically confirm the temporary avatar by calling
              :py:meth:`confirm_user_avatar` with the return value of this method. (Default: ``False``)

        """
        size_from_file = os.path.getsize(filename)
        if size != size_from_file:
            size = size_from_file

        # remove path from filename
        filename = os.path.split(filename)[1]

        params: dict[str, str | int] = {
            "username": user,
            "filename": filename,
            "size": size,
        }

        headers: dict[str, Any]
        headers = {"X-Atlassian-Token": "no-check"}
        if contentType is not None:
            headers["content-type"] = contentType
        else:
            # try to detect content-type, this may return None
            headers["content-type"] = self._get_mime_type(avatar_img)

        url = self._get_url("user/avatar/temporary")
        r = self._session.post(url, params=params, headers=headers, data=avatar_img)

        cropping_properties: dict[str, Any] = json_loads(r)
        if auto_confirm:
            return self.confirm_user_avatar(user, cropping_properties)
        else:
            return cropping_properties

    def confirm_user_avatar(
        self, user: str, cropping_properties: dict[str, Any]
    ) -> dict[str, Any]:
        """Confirm the temporary avatar image previously uploaded with the specified cropping.

        After a successful registry with :py:meth:`create_temp_user_avatar`, use this method to confirm the avatar for use.
        The final avatar can be a subarea of the uploaded image, which is customized with the ``cropping_properties``:
        the return value of :py:meth:`create_temp_user_avatar` should be used for this argument.

        Args:
            user (str): the user to confirm the avatar for
            cropping_properties (Dict[str,Any]): a dict of cropping properties from :py:meth:`create_temp_user_avatar`
        """
        data = cropping_properties
        url = self._get_url("user/avatar")
        r = self._session.post(url, params={"username": user}, data=json.dumps(data))

        return json_loads(r)

    def set_user_avatar(self, username: str, avatar: str) -> Response:
        """Set a user's avatar.

        Args:
            username (str): the user to set the avatar for
            avatar (str): ID of the avatar to set

        Returns:
            Response
        """
        return self._set_avatar(
            {"username": username}, self._get_url("user/avatar"), avatar
        )

    def delete_user_avatar(self, username: str, avatar: str) -> Response:
        """Delete a user's avatar.

        Args:
            username (str): the user to delete the avatar from
            avatar (str): ID of the avatar to remove

        Returns:
            Response
        """
        params = {"username": username}
        url = self._get_url("user/avatar/" + avatar)
        return self._session.delete(url, params=params)

    @translate_resource_args
    def delete_remote_link(
        self,
        issue: str | int | Issue,
        *,
        internal_id: str | None = None,
        global_id: str | None = None,
    ) -> Response:
        """Delete remote link from issue by internalId or globalId.

        Args:
            issue (str | int | Issue): Key (or Issue) of Issue
            internal_id (Optional[str]): InternalID of the remote link to delete
            global_id (Optional[str]): GlobalID of the remote link to delete

        Returns:
            Response
        """
        if not ((internal_id is None) ^ (global_id is None)):
            raise ValueError("Must supply either 'internal_id' XOR 'global_id'.")

        if internal_id is not None:
            url = self._get_url(f"issue/{issue}/remotelink/{internal_id}")
        elif global_id is not None:
            # stop "&" and other special characters in global_id from messing around with the query
            global_id = urllib.parse.quote(global_id, safe="")
            url = self._get_url(f"issue/{issue}/remotelink?globalId={global_id}")

        return self._session.delete(url)

    def search_users(
        self,
        user: str | None = None,
        startAt: int = 0,
        maxResults: int = 50,
        includeActive: bool = True,
        includeInactive: bool = False,
        query: str | None = None,
    ) -> ResultList[User]:
        """Get a list of user Resources that match the specified search string.

        "username" query parameter is deprecated in Jira Cloud; the expected parameter now is "query", which can just be the full email again.
        But the "user" parameter is kept for backwards compatibility, i.e. Jira Server/Data Center.

        Args:
            user (Optional[str]): a string to match usernames, name or email against.
            startAt (int): index of the first user to return.
            maxResults (int): maximum number of users to return. If maxResults evaluates as False, it will try to get all items in batches.
            includeActive (bool): True to include active users in the results. (Default: ``True``)
            includeInactive (bool): True to include inactive users in the results. (Default: ``False``)
            query (Optional[str]): Search term. It can just be the email.

        Returns:
            ResultList[User]
        """
        if not user and not query:
            raise ValueError("Either 'user' or 'query' arguments must be specified.")

        params = {
            "username": user,
            "query": query,
            "includeActive": includeActive,
            "includeInactive": includeInactive,
        }

        return self._fetch_pages(User, None, "user/search", startAt, maxResults, params)

    def search_allowed_users_for_issue(
        self,
        user: str,
        issueKey: str | None = None,
        projectKey: str | None = None,
        startAt: int = 0,
        maxResults: int = 50,
    ) -> ResultList:
        """Get a list of user Resources that match a username string and have browse permission for the issue or project.

        Args:
            user (str): a string to match usernames against.
            issueKey (Optional[str]): find users with browse permission for this issue.
            projectKey (Optional[str]): find users with browse permission for this project.
            startAt (int): index of the first user to return. (Default: ``0``)
            maxResults (int): maximum number of users to return. If maxResults evaluates as False, it will try to get all items in batches. (Default: ``50``)

        Returns:
            ResultList
        """
        params = {"query" if self._is_cloud else "username": user}
        if issueKey is not None:
            params["issueKey"] = issueKey
        if projectKey is not None:
            params["projectKey"] = projectKey
        return self._fetch_pages(
            User, None, "user/viewissue/search", startAt, maxResults, params
        )

    # Versions

    @translate_resource_args
    def create_version(
        self,
        name: str,
        project: str | Project,
        description: str | None = None,
        releaseDate: Any | None = None,
        startDate: Any | None = None,
        archived: bool = False,
        released: bool = False,
    ) -> Version:
        """Create a version in a project and return a Resource for it.

        Args:
            name (str): name of the version to create
            project (str | Project): key of the project to create the version in
            description (str): a description of the version
            releaseDate (Optional[Any]): the release date assigned to the version
            startDate (Optional[Any]): The start date for the version
            archived (bool): True to create an archived version. (Default: ``False``)
            released (bool): True to create a released version. (Default: ``False``)

        Returns:
            Version
        """
        data = {
            "name": name,
            "project": project.key if isinstance(project, Project) else project,
            "archived": archived,
            "released": released,
        }
        if description is not None:
            data["description"] = description
        if releaseDate is not None:
            data["releaseDate"] = releaseDate
        if startDate is not None:
            data["startDate"] = startDate

        url = self._get_url("version")
        r = self._session.post(url, data=json.dumps(data))
        version = Version(self._options, self._session, raw=json_loads(r))
        return version

    def move_version(
        self, id: str | int, after: str | None = None, position: str | None = None
    ) -> Version:
        """Move a version within a project's ordered version list and return a new version Resource for it.

        One, but not both, of ``after`` and ``position`` must be specified.

        Args:
            id (str | int): ID of the version to move
            after (str): the self attribute of a version to place the specified version after (that is, higher in the list)
            position (Optional[str]): the absolute position to move this version to: must be one of ``First``, ``Last``, ``Earlier``, or ``Later``

        Returns:
            Version
        """
        data = {}
        if after is not None:
            data["after"] = after
        elif position is not None:
            data["position"] = position

        url = self._get_url(f"version/{id}/move")
        r = self._session.post(url, data=json.dumps(data))

        version = Version(self._options, self._session, raw=json_loads(r))
        return version

    def version(self, id: str | int, expand: Any | None = None) -> Version:
        """Get a version Resource.

        Args:
            id (str | int): ID of the version to get
            expand (Optional[Any]): extra information to fetch inside each resource

        Returns:
            Version
        """
        version = Version(self._options, self._session)
        params = {}
        if expand is not None:
            params["expand"] = expand
        version.find(id, params=params)
        return version

    def version_count_related_issues(self, id: str | int) -> dict[str, Any]:
        """Get a dict of the counts of issues fixed and affected by a version.

        Args:
            id (str | int): the version to count issues for
        """
        r_json: dict[str, Any] = self._get_json(f"version/{id}/relatedIssueCounts")
        del r_json["self"]  # this isn't really an addressable resource
        return r_json

    def version_count_unresolved_issues(self, id: str | int) -> int:
        """Get the number of unresolved issues for a version.

        Args:
            id (str | int): ID of the version to count issues for
        """
        r_json: dict[str, Any] = self._get_json(f"version/{id}/unresolvedIssueCount")
        return r_json["issuesUnresolvedCount"]

    # Session authentication

    def session(self) -> User:
        """Get a dict of the current authenticated user's session information.

        Returns:
            User
        """
        url = "{server}{auth_url}".format(**self._options)
        r = self._session.get(url)

        user = User(self._options, self._session, json_loads(r))
        return user

    def kill_session(self) -> Response:
        """Destroy the session of the current authenticated user.

        Returns:
            Response
        """
        url = self.server_url + "/rest/auth/latest/session"
        return self._session.delete(url)

    # Websudo
    def kill_websudo(self) -> Response | None:
        """Destroy the user's current WebSudo session.

        Works only for non-cloud deployments, for others does nothing.

        Returns:
            Optional[Response]
        """
        if not self._is_cloud:
            url = self.server_url + "/rest/auth/1/websudo"
            return self._session.delete(url)
        return None

    # Utilities
    def _create_http_basic_session(self, username: str, password: str) -> None:
        """Creates a basic http session.

        Args:
            username (str): Username for the session
            password (str): Password for the username

        Returns:
            ResilientSession
        """
        self._session.auth = (username, password)

    def _create_oauth_session(self, oauth: dict[str, Any]) -> None:
        from oauthlib.oauth1 import SIGNATURE_HMAC_SHA1 as DEFAULT_SHA
        from requests_oauthlib import OAuth1

        try:
            from oauthlib.oauth1 import SIGNATURE_RSA as FALLBACK_SHA
        except ImportError:
            FALLBACK_SHA = DEFAULT_SHA  # type: ignore
            self.log.debug("Fallback SHA 'SIGNATURE_RSA_SHA1' could not be imported.")

        for sha_type in (oauth.get("signature_method"), DEFAULT_SHA, FALLBACK_SHA):
            if sha_type is None:
                continue
            oauth_instance = OAuth1(
                oauth["consumer_key"],
                rsa_key=oauth["key_cert"],
                signature_method=sha_type,
                resource_owner_key=oauth["access_token"],
                resource_owner_secret=oauth["access_token_secret"],
            )
            self._session.auth = oauth_instance
            try:
                self.myself()
                self.log.debug(f"OAuth1 succeeded with signature_method={sha_type}")
                return  # successful response, return with happy session
            except JIRAError:
                self.log.exception(
                    f"Failed to create OAuth session with signature_method={sha_type}.\n"
                    + "Attempting fallback method(s)."
                    + "Consider specifying the signature via oauth['signature_method']."
                )
                if sha_type is FALLBACK_SHA:
                    raise  # We have exhausted our options, bubble up exception

    def _create_kerberos_session(
        self,
        kerberos_options: dict[str, Any] | None = None,
    ) -> None:
        if kerberos_options is None:
            kerberos_options = {}

        from requests_kerberos import DISABLED, OPTIONAL, HTTPKerberosAuth

        if kerberos_options.get("mutual_authentication", "OPTIONAL") == "OPTIONAL":
            mutual_authentication = OPTIONAL
        elif kerberos_options.get("mutual_authentication") == "DISABLED":
            mutual_authentication = DISABLED
        else:
            raise ValueError(
                "Unknown value for mutual_authentication: {}".format(
                    kerberos_options["mutual_authentication"]
                )
            )

        self._session.auth = HTTPKerberosAuth(
            mutual_authentication=mutual_authentication
        )

    def _add_client_cert_to_session(self) -> None:
        """Adds the client certificate to the session.

        If configured through the constructor.

        https://docs.python-requests.org/en/latest/user/advanced/#client-side-certificates
        - str: a single file (containing the private key and the certificate)
        - Tuple[str,str] a tuple of both files’ paths
        """
        client_cert: str | tuple[str, str] = self._options["client_cert"]
        self._session.cert = client_cert

    def _add_ssl_cert_verify_strategy_to_session(self) -> None:
        """Adds verification strategy for host SSL certificates.

        If configured through the constructor.

        https://docs.python-requests.org/en/latest/user/advanced/#ssl-cert-verification
        - str: Path to a `CA_BUNDLE` file or directory with certificates of trusted CAs.
        - bool: True/False
        """
        ssl_cert: bool | str = self._options["verify"]
        self._session.verify = ssl_cert

    @staticmethod
    def _timestamp(dt: datetime.timedelta | None = None) -> int:
        t = datetime.datetime.utcnow()
        if dt is not None:
            t += dt
        return calendar.timegm(t.timetuple())

    def _create_jwt_session(self, jwt: dict[str, Any]) -> None:
        try:
            jwt_auth = JWTAuth(jwt["secret"], alg="HS256")
        except NameError as e:
            self.log.error("JWT authentication requires requests_jwt")
            raise e
        jwt_auth.set_header_format("JWT %s")

        jwt_auth.add_field("iat", lambda req: JIRA._timestamp())
        jwt_auth.add_field(
            "exp", lambda req: JIRA._timestamp(datetime.timedelta(minutes=3))
        )
        jwt_auth.add_field("qsh", QshGenerator(self._options["context_path"]))
        for f in jwt["payload"].items():
            jwt_auth.add_field(f[0], f[1])
        self._session.auth = jwt_auth

    def _create_token_session(self, token_auth: str) -> None:
        """Creates token-based session.

        Header structure: "authorization": "Bearer <token_auth>".
        """
        self._session.auth = TokenAuth(token_auth, session=self._session)

    def _set_avatar(
        self, params: dict[str, str] | None, url: str, avatar: str
    ) -> Response:
        data = {"id": avatar}
        return self._session.put(url, params=params, data=json.dumps(data))

    def _get_internal_url(self, path: str, base: str = JIRA_BASE_URL) -> str:
        """Returns the full internal api url based on Jira base url and the path provided.

        Using the API version specified during the __init__.

        Args:
          path (str): The subpath desired.
          base (Optional[str]): The base url which should be prepended to the path

        Returns:
          str: Fully qualified URL
        """
        options = self._options.copy()
        options.update(
            {
                "path": path,
                "rest_api_version": "latest",
                "rest_path": "internal",
            }
        )
        return base.format(**options)

    def _get_url(self, path: str, base: str = JIRA_BASE_URL) -> str:
        """Returns the full url based on Jira base url and the path provided.

        Using the API version specified during the __init__.

        Args:
            path (str): The subpath desired.
            base (Optional[str]): The base url which should be prepended to the path

        Returns:
            str: Fully qualified URL
        """
        options = self._options.copy()
        options.update({"path": path})
        return base.format(**options)

    def _get_latest_url(self, path: str, base: str = JIRA_BASE_URL) -> str:
        """Returns the full url based on Jira base url and the path provided.

        Using the latest API endpoint.

        Args:
            path (str): The subpath desired.
            base (Optional[str]): The base url which should be prepended to the path

        Returns:
            str: Fully qualified URL
        """
        options = self._options.copy()
        options.update({"path": path, "rest_api_version": "latest"})
        return base.format(**options)

    def _get_json(
        self,
        path: str,
        params: dict[str, Any] | None = None,
        base: str = JIRA_BASE_URL,
        use_post: bool = False,
    ) -> Any:
        """Get the json for a given path and params.

        Args:
            path (str): The subpath required
            params (Optional[Dict[str, Any]]): Parameters to filter the json query.
            base (Optional[str]): The Base Jira URL, defaults to the instance base.
            use_post (bool): Use POST endpoint instead of GET endpoint.

        Returns:
            Union[Dict[str, Any], List[Dict[str, str]]]
        """
        url = self._get_url(path, base)
        r = (
            self._session.post(url, data=json.dumps(params))
            if use_post
            else self._session.get(url, params=params)
        )
        try:
            r_json = json_loads(r)
        except ValueError as e:
            self.log.error(f"{e}\n{r.text if r else r}")
            raise e
        return r_json

    def _find_for_resource(
        self,
        resource_cls: Any,
        ids: tuple[str | int | Resource, ...] | int | str | Resource,
        expand: str | None = None,
    ) -> Any:
        """Uses the find method of the provided Resource class.

        Args:
            resource_cls (Any): Any instance of :py:class`Resource`
            ids (tuple[str | int | Resource, ...] | int | str | Resource): The arguments to the Resource's ``find()``
            expand ([type], optional): The value for the expand property in the Resource's ``find()`` params. Defaults to None.

        Raises:
            JIRAError: If the Resource cannot be found

        Returns:
            Any: A class of the same type as ``resource_cls``
        """
        # str() of an Issue or Project is its key.
        find_ids: tuple[str | int, ...] | int | str
        if isinstance(ids, tuple):
            find_ids = tuple(str(i) if isinstance(i, Resource) else i for i in ids)
        else:
            find_ids = str(ids) if isinstance(ids, Resource) else ids
        resource = resource_cls(self._options, self._session)
        params = {}
        if expand is not None:
            params["expand"] = expand
        resource.find(id=find_ids, params=params)
        if not resource:
            raise JIRAError("Unable to find resource %s(%s)", resource_cls, str(ids))
        return resource

    def _get_mime_type(self, buff: bytes) -> str:
        """Get the MIME type for a given stream of bytes of an avatar.

        Args:
            buff (bytes): Stream of bytes

        Returns:
            str: the MIME type

        Raises:
            ValueError: if the bytes are not one of the formats Jira documents.
                Jira rejects an avatar upload without a content type, so the
                request would fail anyway.
        """
        for signature, mime_type in _AVATAR_SIGNATURES:
            if buff.startswith(signature):
                return mime_type
        if _is_wbmp(buff):
            return "image/vnd.wap.wbmp"
        raise ValueError(
            "Couldn't detect the avatar image format. Jira accepts BMP, GIF,"
            " JPEG, PNG and WBMP. Specify the 'contentType' parameter explicitly."
        )

    def rename_user(self, old_user: str, new_user: str) -> None:
        """Rename a Jira user.

        Args:
            old_user (str): Old username login
            new_user (str): New username login
        """
        if self._version > (6, 0, 0):
            url = self._get_latest_url("user")
            payload = {"name": new_user}
            params = {"username": old_user}

            # raw displayName
            self.log.debug(f"renaming {self.user(old_user).emailAddress}")

            self._session.put(url, params=params, data=json.dumps(payload))
        else:
            raise NotImplementedError(
                "Support for renaming users in Jira < 6.0.0 has been removed."
            )

    def delete_user(self, username: str) -> bool:
        """Deletes a Jira User.

        Args:
            username (str): Username to delete

        Returns:
            bool: Success of user deletion
        """
        url = self._get_latest_url(f"user/?username={username}")

        r = self._session.delete(url)
        if 200 <= r.status_code <= 299:
            return True
        self.log.error(r.status_code)
        return False

    def deactivate_user(self, username: str) -> str | int:
        """Disable/deactivate the user.

        Args:
            username (str): User to be deactivated.

        Returns:
            Union[str, int]
        """
        if self._is_cloud:
            # Disabling users now needs cookie auth in the Cloud -
            # see https://jira.atlassian.com/browse/ID-6230
            if "authCookie" not in vars(self):
                user = self.session()
                if user.raw is None:
                    raise JIRAError("Can not log in!")
                self.authCookie = "{}={}".format(
                    user.raw["session"]["name"],
                    user.raw["session"]["value"],
                )
            url = (
                self._options["server"]
                + f"/admin/rest/um/1/user/deactivate?username={username}"
            )
            # We can't use our existing session here
            # this endpoint is fragile and objects to extra headers
            try:
                r = requests.post(
                    url,
                    headers={
                        "Cookie": self.authCookie,
                        "Content-Type": "application/json",
                    },
                    proxies=self._session.proxies,
                    data={},
                )
                if r.status_code == 200:
                    return True
                self.log.warning(
                    f"Got response from deactivating {username}: {r.status_code}"
                )
                return r.status_code
            except Exception as e:
                self.log.error(f"Error Deactivating {username}: {e}")
                raise JIRAError(f"Error Deactivating {username}: {e}")
        else:
            url = self.server_url + "/secure/admin/user/EditUser.jspa"
            self._options["headers"]["Content-Type"] = (
                "application/x-www-form-urlencoded; charset=UTF-8"
            )
            user = self.user(username)
            userInfo = {
                "inline": "true",
                "decorator": "dialog",
                "username": user.name,
                "fullName": user.displayName,
                "email": user.emailAddress,
                "editName": user.name,
            }
            try:
                r = self._session.post(
                    url, headers=self._options["headers"], data=userInfo
                )
                if r.status_code == 200:
                    return True
                self.log.warning(
                    f"Got response from deactivating {username}: {r.status_code}"
                )
                return r.status_code
            except Exception as e:
                self.log.error(f"Error Deactivating {username}: {e}")
                raise JIRAError(f"Error Deactivating {username}: {e}")

    def reindex(self, force: bool = False, background: bool = True) -> bool:
        """Start jira re-indexing. Returns True if reindexing is in progress or not needed, or False.

        If you call reindex() without any parameters it will perform a background reindex only if Jira thinks it should do it.

        Args:
            force (bool): True to reindex even if Jira doesn't say this is needed. (Default: ``False``)
            background (bool): True to reindex in background, slower but does not impact the users. (Default: ``True``)

        Returns:
            bool: True if reindexing is in progress or not needed
        """
        # /secure/admin/IndexAdmin.jspa
        # /secure/admin/jira/IndexProgress.jspa?taskId=1
        indexingStrategy = "background" if background else "stoptheworld"
        url = self.server_url + "/secure/admin/jira/IndexReIndex.jspa"

        r = self._session.get(url, headers=self._options["headers"])
        if r.status_code == 503:
            # self.log.warning("Jira returned 503, this could mean that a full reindex is in progress.")
            return 503  # type: ignore # FIXME: is this a bug?

        if (
            not r.text.find("To perform the re-index now, please go to the")
            and not force
        ):
            return True

        if r.text.find("All issues are being re-indexed"):
            self.log.warning("Jira re-indexing is already running.")
            return True  # still reindexing is considered still a success

        if r.text.find("To perform the re-index now, please go to the") or force:
            r = self._session.post(
                url,
                headers=self._options["headers"],
                params={"indexingStrategy": indexingStrategy, "reindex": "Re-Index"},
            )
            if r.text.find("All issues are being re-indexed") != -1:
                return True

        self.log.error("Failed to reindex jira, probably a bug.")
        return False

    def backup(
        self, filename: str = "backup.zip", attachments: bool = False
    ) -> bool | int | None:
        """Will call jira export to backup as zipped xml. Returning with success does not mean that the backup process finished.

        Args:
            filename (str): the filename for the backup (Default: "backup.zip")
            attachments (bool): True to also backup attachments (Default: ``False``)

        Returns:
            Union[bool, int]: Returns True if successful else it returns the statuscode of the Response or False
        """
        payload: Any  # _session.post is pretty open
        if self._is_cloud:
            url = self.server_url + "/rest/backup/1/export/runbackup"
            payload = json.dumps({"cbAttachments": attachments})
            self._options["headers"]["X-Requested-With"] = "XMLHttpRequest"
        else:
            url = self.server_url + "/secure/admin/XmlBackup.jspa"
            payload = {"filename": filename}
        try:
            r = self._session.post(url, headers=self._options["headers"], data=payload)
            if r.status_code == 200:
                return True
            self.log.warning(f"Got {r.status_code} response from calling backup.")
            return r.status_code
        except Exception as e:
            self.log.error("I see %s", e)
        return False

    def backup_progress(self) -> dict[str, Any] | None:
        """Return status of cloud backup as a dict.

        Is there a way to get progress for Server version?

        Returns:
            Optional[Dict[str, Any]]
        """
        epoch_time = int(time.time() * 1000)
        if self._is_cloud:
            url = self.server_url + f"/rest/obm/1.0/getprogress?_={epoch_time:i}"
        else:
            self.log.warning("This functionality is not available in Server version")
            return None
        r = self._session.get(url, headers=self._options["headers"])
        # This is weird. I used to get xml, but now I'm getting json
        try:
            return json.loads(r.text)
        except Exception:
            import defusedxml.ElementTree as etree

            progress = {}
            try:
                root = etree.fromstring(r.text)
            except etree.ParseError as pe:
                self.log.warning(
                    f"Unable to find backup info. You probably need to initiate a new backup. {pe}"
                )
                return None
            for k in root.keys():
                progress[k] = root.get(k)
            return progress

    def backup_complete(self) -> bool | None:
        """Return boolean based on 'alternativePercentage' and 'size' returned from backup_progress (cloud only)."""
        if not self._is_cloud:
            self.log.warning("This functionality is not available in Server version")
            return None
        status = self.backup_progress()
        if not status:
            raise RuntimeError("Failed to retrieve backup progress.")
        perc_search = re.search(r"\s([0-9]*)\s", status["alternativePercentage"])
        perc_complete = int(
            perc_search.group(1)  # type: ignore # ignore that re.search can return None
        )
        file_size = int(status["size"])
        return perc_complete >= 100 and file_size > 0

    def backup_download(self, filename: str | None = None) -> None:
        """Download backup file from WebDAV (cloud only)."""
        if not self._is_cloud:
            self.log.warning("This functionality is not available in Server version")
            return None
        progress = self.backup_progress()
        if not progress:
            raise RuntimeError("Unable to retrieve backup progress.")
        remote_file = progress["fileName"]
        local_file = filename or remote_file
        url = self.server_url + "/webdav/backupmanager/" + remote_file
        try:
            self.log.debug(f"Writing file to {local_file}")
            with open(local_file, "wb") as file:
                try:
                    resp = self._session.get(
                        url, headers=self._options["headers"], stream=True
                    )
                except Exception:
                    raise JIRAError()
                if not resp.ok:
                    self.log.error(f"Something went wrong with download: {resp.text}")
                    raise JIRAError(resp.text)
                for block in resp.iter_content(1024):
                    file.write(block)
        except JIRAError as je:
            self.log.error(f"Unable to access remote backup file: {je}")
        except OSError as ioe:
            self.log.error(ioe)
        return None

    def current_user(self, field: str | None = None) -> str:
        """Return the `accountId` (Cloud) else `username` of the current user.

        For anonymous users it will return a value that evaluates as False.

        Args:
            field (Optional[str]): the name of the identifier field.
              Defaults to "accountId" for Jira Cloud, else "username"

        Returns:
            str: User's `accountId` (Cloud) else `username`.
        """
        if not hasattr(self, "_myself"):
            url = self._get_url("myself")
            r = self._session.get(url, headers=self._options["headers"])

            r_json: dict[str, str] = json_loads(r)
            self._myself = r_json

        if field is None:
            # Note: For Self-Hosted 'displayName' can be changed,
            # but 'name' and 'key' cannot, so should be identifying properties.
            field = "accountId" if self._is_cloud else "name"

        return self._myself[field]

    def delete_project(
        self, pid: str | int | Project, enable_undo: bool = True
    ) -> bool | None:
        """Delete project from Jira.

        Args:
            pid (str | int | Project): Jira projectID or Project or slug.
            enable_undo (bool): Jira Cloud only. True moves to 'Trash'. False permanently deletes.

        Raises:
            JIRAError:  If project not found or not enough permissions
            ValueError: If pid parameter is not Project, slug or ProjectID

        Returns:
            bool: True if project was deleted
        """
        # allows us to call it with Project objects
        if isinstance(pid, Project) and hasattr(pid, "id"):
            pid = str(pid.id)

        url = self._get_url(f"project/{pid}")
        r = self._session.delete(url, params={"enableUndo": enable_undo})
        if r.status_code == 403:
            raise JIRAError("Not enough permissions to delete project")
        if r.status_code == 404:
            raise JIRAError("Project not found in Jira")
        return r.ok

    def _gain_sudo_session(self, options: dict[str, str], destination: str) -> Response:
        url = self.server_url + "/secure/admin/WebSudoAuthenticate.jspa"

        if not self._session.auth:
            self._session.auth = get_netrc_auth(url)

        payload = {
            "webSudoPassword": self._session.auth[1],  # type: ignore[index] #TODO
            "webSudoDestination": destination,
            "webSudoIsPost": "true",
        }

        payload.update(options)

        return self._session.post(
            url,
            headers=CaseInsensitiveDict(
                {"content-type": "application/x-www-form-urlencoded"}
            ),
            data=payload,
        )

    @cache
    def templates(self) -> dict:
        url = self.server_url + "/rest/project-templates/latest/templates"

        r = self._session.get(url)
        data: dict[str, Any] = json_loads(r)

        templates = {}
        if "projectTemplatesGroupedByType" in data:
            for group in data["projectTemplatesGroupedByType"]:
                for t in group["projectTemplates"]:
                    templates[t["name"]] = t
        # pprint(templates.keys())
        return templates

    @cache
    def permissionschemes(self) -> list[dict[str, Any]]:
        url = self._get_url("permissionscheme")

        r = self._session.get(url)
        data: dict[str, Any] = json_loads(r)

        return data["permissionSchemes"]

    @cache
    def issue_type_schemes(
        self, expand_projects: bool = False, expand_issue_types: bool = False
    ) -> list[dict[str, Any]]:
        """Get all issue type schemes defined (Admin required).

        Args:
            expand_projects (bool): Include the projects each scheme is assigned to.
              Jira Cloud only: Server and Data Center warn and ignore it, use
              :py:meth:`get_issue_type_scheme_associations` there instead.
            expand_issue_types (bool): Include the issue types of each scheme.

        Returns:
            List[Dict[str, Any]]: The raw issue type schemes. Cloud wraps each expanded
            field in a page object (``{"values": [...], "isLast": ...}``) that holds only
            the first page, Server and Data Center give a plain list.
        """
        # Cloud pages the schemes under "values" and expands "projects" and "issueTypes":
        # https://developer.atlassian.com/cloud/jira/platform/rest/v2/api-group-issue-type-schemes/#api-rest-api-2-issuetypescheme-get
        # Server and DC return every scheme under "schemes" in one response, and only
        # expand issue types, as "schemes.issueTypes":
        # https://developer.atlassian.com/server/jira/platform/rest/v11002/api-group-issuetypescheme/
        if self._is_cloud:
            expand = [
                name
                for name, wanted in (
                    ("projects", expand_projects),
                    ("issueTypes", expand_issue_types),
                )
                if wanted
            ]
            schemes = self._fetch_pages(
                IssueTypeScheme,
                "values",
                "issuetypescheme",
                maxResults=False,
                params={"expand": ",".join(expand)} if expand else None,
            )
            return [scheme.raw for scheme in schemes if scheme.raw is not None]

        if expand_projects:
            warnings.warn(
                "issue_type_schemes() ignored expand_projects: Jira Server and Data"
                " Center cannot expand projects here. Use"
                " get_issue_type_scheme_associations() instead.",
                stacklevel=2,
            )
        data: dict[str, Any] = self._get_json(
            "issuetypescheme",
            params={"expand": "schemes.issueTypes"} if expand_issue_types else None,
        )
        return data["schemes"]

    @cache
    def issuesecurityschemes(self) -> list[dict[str, Any]]:
        url = self._get_url("issuesecurityschemes")

        r = self._session.get(url)
        data: dict[str, Any] = json_loads(r)

        return data["issueSecuritySchemes"]

    @cache
    def projectcategories(self) -> list[dict[str, Any]]:
        url = self._get_url("projectCategory")

        r = self._session.get(url)
        data = json_loads(r)

        return data

    @cache
    def avatars(self, entity: str = "project") -> list[dict[str, Any]]:
        url = self._get_url(f"avatar/{entity}/system")

        r = self._session.get(url)
        data: dict[str, Any] = json_loads(r)

        return data["system"]

    @cache
    def notificationschemes(self) -> list[dict[str, Any]]:
        # TODO(ssbarnea): implement pagination support
        url = self._get_url("notificationscheme")

        r = self._session.get(url)
        data: dict[str, Any] = json_loads(r)
        return data["values"]

    @cache
    def screens(self) -> list[dict[str, Any]]:
        # TODO(ssbarnea): implement pagination support
        url = self._get_url("screens")

        r = self._session.get(url)
        data: dict[str, Any] = json_loads(r)
        return data["values"]

    @cache
    def workflowscheme(self) -> Any:
        # TODO(ssbarnea): implement pagination support
        url = self._get_url("workflowschemes")

        r = self._session.get(url)
        data = json_loads(r)
        return data  # ['values']

    @cache
    def workflows(self) -> Any:
        # TODO(ssbarnea): implement pagination support
        url = self._get_url("workflow")

        r = self._session.get(url)
        data = json_loads(r)
        return data  # ['values']

    def delete_screen(self, id: str) -> dict[str, Any]:
        url = self._get_url(f"screens/{id}")

        r = self._session.delete(url)
        data = json_loads(r)

        self.screens.cache_clear()
        return data

    def delete_permissionscheme(self, id: str) -> dict[str, Any]:
        url = self._get_url(f"permissionscheme/{id}")

        r = self._session.delete(url)
        data = json_loads(r)

        self.permissionschemes.cache_clear()
        return data

    def get_issue_type_scheme_associations(self, id: str) -> list[Project]:
        """For the specified issue type scheme, returns all of the associated projects. (Admin required).

        Args:
            id (str): The issue type scheme id.

        Returns:
            List[Project]: Associated Projects for the Issue Type Scheme.
        """
        url = self._get_url(f"issuetypescheme/{id}/associations")
        r = self._session.get(url)
        data = json_loads(r)
        return data

    def create_project(
        self,
        key: str,
        name: str | None = None,
        assignee: str | None = None,
        ptype: str = "software",
        template_name: str | None = None,
        avatarId: int | None = None,
        issueSecurityScheme: int | None = None,
        permissionScheme: int | None = None,
        projectCategory: int | None = None,
        notificationScheme: int = 10000,
        categoryId: int | None = None,
        url: str = "",
    ) -> dict[str, Any]:
        """Create a project with the specified parameters.

        Args:
            key (str): Mandatory. Must match Jira project key requirements, usually only 2-10 uppercase characters.
            name (Optional[str]): If not specified it will use the key value.
            assignee (Optional[str]): Key of the lead, if not specified it will use current user.
            ptype (Optional[str]): Determines the type of project that should be created. Defaults to 'software'.
            template_name (Optional[str]): Is used to create a project based on one of the existing project templates.
              If `template_name` is not specified, then it should use one of the default values.
            avatarId (Optional[int]): ID of the avatar to use for the project.
            issueSecurityScheme (Optional[int]): Determines the security scheme to use. If none provided, will fetch the
              scheme named 'Default' or the first scheme returned.
            permissionScheme (Optional[int]): Determines the permission scheme to use. If none provided, will fetch the
              scheme named 'Default Permission Scheme' or the first scheme returned.
            projectCategory (Optional[int]): Determines the category the project belongs to. If none provided,
              will fetch the one named 'Default' or the first category returned.
            notificationScheme (Optional[int]): Determines the notification scheme to use.
            categoryId (Optional[int]): Same as projectCategory. Can be used interchangeably.
            url (Optional[str]): A link to information about the project, such as documentation.

        Returns:
            Dict[str, Any]: The ``id``, ``key`` and ``self`` URL of the new project.
        """
        template_key = None

        if assignee is None:
            assignee = self.current_user()
        if name is None:
            name = key

        ps_list: list[dict[str, Any]]

        if permissionScheme is None:
            ps_list = self.permissionschemes()
            for sec in ps_list:
                if sec["name"] == "Default Permission Scheme":
                    permissionScheme = sec["id"]
                    break
            if permissionScheme is None and ps_list:
                permissionScheme = ps_list[0]["id"]
        if permissionScheme is None:
            raise RuntimeError("Unable to identify valid permissionScheme")

        if issueSecurityScheme is None:
            ps_list = self.issuesecurityschemes()
            for sec in ps_list:
                if sec["name"] == "Default":  # no idea which one is default
                    issueSecurityScheme = sec["id"]
                    break
            if issueSecurityScheme is None and ps_list:
                issueSecurityScheme = ps_list[0]["id"]
        # issueSecurityScheme staying None is fine - the payload below
        # (`if issueSecurityScheme:`) omits the field, which makes Jira
        # fall back to no scheme. A vanilla atlas-run-standalone Jira
        # has no schemes configured by default, and the test suite must
        # not hard-fail on that.

        # If categoryId provided instead of projectCategory, attribute the categoryId value
        # to the projectCategory variable
        projectCategory = (
            categoryId if categoryId and not projectCategory else projectCategory
        )

        if projectCategory is None:
            ps_list = self.projectcategories()
            for sec in ps_list:
                if sec["name"] == "Default":  # no idea which one is default
                    projectCategory = sec["id"]
                    break
            if projectCategory is None and ps_list:
                projectCategory = ps_list[0]["id"]
        # <beep> Atlassian for failing to provide an API to get projectTemplateKey values
        #  Possible values are just hardcoded and obviously depending on Jira version.
        # https://developer.atlassian.com/cloud/jira/platform/rest/v3/?_ga=2.88310429.766596084.1562439833-992274574.1559129176#api-rest-api-3-project-post
        # https://jira.atlassian.com/browse/JRASERVER-59658
        # preference list for picking a default template
        if not template_name:
            # https://confluence.atlassian.com/jirakb/creating-projects-via-rest-api-in-jira-963651978.html
            template_key = (
                "com.pyxis.greenhopper.jira:gh-simplified-basic"
                if self._is_cloud
                else "com.pyxis.greenhopper.jira:basic-software-development-template"
            )
        else:
            template_key = template_name

        # https://developer.atlassian.com/cloud/jira/platform/rest/v2/api-group-projects/#api-rest-api-2-project-get
        # template_keys = [
        #     "com.pyxis.greenhopper.jira:gh-simplified-agility-kanban",
        #     "com.pyxis.greenhopper.jira:gh-simplified-agility-scrum",
        #     "com.pyxis.greenhopper.jira:gh-simplified-basic",
        #     "com.pyxis.greenhopper.jira:gh-simplified-kanban-classic",
        #     "com.pyxis.greenhopper.jira:gh-simplified-scrum-classic",
        #     "com.atlassian.servicedesk:simplified-it-service-desk",
        #     "com.atlassian.servicedesk:simplified-internal-service-desk",
        #     "com.atlassian.servicedesk:simplified-external-service-desk",
        #     "com.atlassian.jira-core-project-templates:jira-core-simplified-content-management",
        #     "com.atlassian.jira-core-project-templates:jira-core-simplified-document-approval",
        #     "com.atlassian.jira-core-project-templates:jira-core-simplified-lead-tracking",
        #     "com.atlassian.jira-core-project-templates:jira-core-simplified-process-control",
        #     "com.atlassian.jira-core-project-templates:jira-core-simplified-procurement",
        #     "com.atlassian.jira-core-project-templates:jira-core-simplified-project-management",
        #     "com.atlassian.jira-core-project-templates:jira-core-simplified-recruitment",
        #     "com.atlassian.jira-core-project-templates:jira-core-simplified-task-",
        #     "com.atlassian.jira.jira-incident-management-plugin:im-incident-management",
        # ]

        # possible_templates = [
        #     "Scrum software development",  # have Bug
        #     "Agility",  # cannot set summary
        #     "Bug tracking",
        #     "JIRA Classic",
        #     "JIRA Default Schemes",
        #     "Basic software development",
        #     "Project management",
        #     "Kanban software development",
        #     "Task management",
        #     "Basic",  # does not have Bug
        #     "Content Management",
        #     "Customer service",
        #     "Document Approval",
        #     "IT Service Desk",
        #     "Lead Tracking",
        #     "Process management",
        #     "Procurement",
        #     "Recruitment",
        # ]

        # templates = self.templates()
        # if not template_name:
        #     for k, v in templates.items():
        #         if v['projectTypeKey'] == type:
        #             template_name = k

        # template_name = next((t for t in templates if t['projectTypeKey'] == 'x'))

        # template_key = templates[template_name]["projectTemplateModuleCompleteKey"]
        # project_type_key = templates[template_name]["projectTypeKey"]

        # https://confluence.atlassian.com/jirakb/creating-a-project-via-rest-based-on-jira-default-schemes-744325852.html
        # see https://confluence.atlassian.com/jirakb/creating-projects-via-rest-api-in-jira-963651978.html
        payload = {
            "name": name,
            "key": key,
            "projectTypeKey": ptype,
            "projectTemplateKey": template_key,
            "leadAccountId" if self._is_cloud else "lead": assignee,
            "assigneeType": "PROJECT_LEAD",
            "description": "",
            # "avatarId": 13946,
            "permissionScheme": int(permissionScheme),
            "notificationScheme": notificationScheme,
            "url": url,
        }
        if issueSecurityScheme:
            payload["issueSecurityScheme"] = int(issueSecurityScheme)
        if projectCategory:
            payload["categoryId"] = int(projectCategory)

        url = self._get_url("project")

        r = self._session.post(url, data=json.dumps(payload))
        r.raise_for_status()
        r_json = json_loads(r)
        return r_json

    def add_user(
        self,
        username: str,
        email: str,
        directoryId: int = 1,
        password: str | None = None,
        fullname: str | None = None,
        notify: bool = False,
        active: bool = True,
        ignore_existing: bool = False,
        application_keys: list | None = None,
    ) -> bool:
        """Create a new Jira user.

        Args:
            username (str): the username of the new user
            email (str): email address of the new user
            directoryId (int): The directory ID the new user should be a part of (Default: ``1``)
            password (Optional[str]): Optional, the password for the new user
            fullname (Optional[str]): Optional, the full name of the new user
            notify (bool): True to send a notification to the new user. (Default: ``False``)
            active (bool): True to make the new user active upon creation. (Default: ``True``)
            ignore_existing (bool): True to ignore existing users. (Default: ``False``)
            application_keys (Optional[list]): Keys of products user should have access to

        Raises:
            JIRAError:  If username already exists and `ignore_existing` has not been set to `True`.

        Returns:
            bool: Whether the user creation was successful.
        """
        if not fullname:
            fullname = username
        # TODO(ssbarnea): default the directoryID to the first directory in jira instead
        # of 1 which is the internal one.
        url = self._get_latest_url("user")

        # implementation based on
        # https://docs.atlassian.com/jira/REST/ondemand/#d2e5173
        x: dict[str, Any] = OrderedDict()

        x["displayName"] = fullname
        x["emailAddress"] = email
        x["name"] = username
        if password:
            x["password"] = password
        if notify:
            x["notification"] = "True"
        if application_keys is not None:
            x["applicationKeys"] = application_keys

        payload = json.dumps(x)
        try:
            self._session.post(url, data=payload)
        except JIRAError as e:
            if e.response is not None:
                err = e.response.json()["errors"]
                if (
                    "username" in err
                    and err["username"] == "A user with that username already exists."
                    and ignore_existing
                ):
                    return True
            raise e
        return True

    def add_user_to_group(self, username: str, group: str) -> bool | dict[str, Any]:
        """Add a user to an existing group.

        Args:
            username (str): Username that will be added to specified group.
            group (str): Group that the user will be added to.

        Returns:
            Union[bool,Dict[str,Any]]: json response from Jira server for success or a value that evaluates as False in case of failure.
        """
        url = self._get_latest_url("group/user")
        x = {"groupname": group}
        y = {"name": username}

        payload = json.dumps(y)

        r: dict[str, Any] = json_loads(self._session.post(url, params=x, data=payload))
        if "name" not in r or r["name"] != group:
            return False
        else:
            return r

    def remove_user_from_group(self, username: str, groupname: str) -> bool:
        """Remove a user from a group.

        Args:
            username (str): The user to remove from the group.
            groupname (str): The group that the user will be removed from.

        Returns:
            bool
        """
        url = self._get_latest_url("group/user")
        x = {"groupname": groupname, "username": username}

        self._session.delete(url, params=x)

        return True

    def role(self) -> list[dict[str, Any]]:
        """Return Jira role information.

        Returns:
            List[Dict[str,Any]]: List of current user roles
        """
        # https://developer.atlassian.com/cloud/jira/platform/rest/v3/?utm_source=%2Fcloud%2Fjira%2Fplatform%2Frest%2F&utm_medium=302#api-rest-api-3-role-get

        url = self._get_latest_url("role")

        r = self._session.get(url)
        data: list[dict[str, Any]] = json_loads(r)
        return data

    # cspell:ignore idalko
    # Experimental support for iDalko Grid, expect API to change as it's using private
    # APIs currently https://support.idalko.com/browse/IGRID-1017
    def get_igrid(self, issueid: str, customfield: str, schemeid: str) -> Any:
        url = self.server_url + "/rest/idalko-igrid/1.0/datagrid/data"
        if str(customfield).isdigit():
            customfield = f"customfield_{customfield}"
        params = {
            "_issueId": issueid,
            "_fieldId": customfield,
            "_confSchemeId": schemeid,
        }
        r = self._session.get(url, headers=self._options["headers"], params=params)
        return json_loads(r)

    """
    Define the functions that interact with Jira Agile.
    """

    @translate_resource_args
    def boards(
        self,
        startAt: int = 0,
        maxResults: int = 50,
        type: str | None = None,
        name: str | None = None,
        projectKeyOrID: str | int | Project | None = None,
    ) -> ResultList[Board]:
        """Get a list of board resources.

        Args:
            startAt: The starting index of the returned boards. Base index: 0.
            maxResults: The maximum number of boards to return per page. Default: 50
            type: Filters results to boards of the specified type. Valid values: scrum, kanban.
            name: Filters results to boards that match or partially match the specified name.
            projectKeyOrID: Filters results to boards that match the specified project key or ID.

        Returns:
            ResultList[Board]
        """
        params: dict[str, str | int] = {}
        if type:
            params["type"] = type
        if name:
            params["name"] = name
        if projectKeyOrID:
            params["projectKeyOrId"] = str(projectKeyOrID)

        return self._fetch_pages(
            Board,
            "values",
            "board",
            startAt,
            maxResults,
            params,
            base=self.AGILE_BASE_URL,
        )

    @translate_resource_args
    def sprints(
        self,
        board_id: int | str,
        extended: bool | None = None,
        startAt: int = 0,
        maxResults: int = 50,
        state: str | None = None,
    ) -> ResultList[Sprint]:
        """Get a list of sprint Resources.

        Args:
            board_id (int | str): the board to get sprints from
            extended (bool): Deprecated.
            startAt (int): the index of the first sprint to return (0 based)
            maxResults (int): the maximum number of sprints to return
            state (str): Filters results to sprints in specified states. Valid values: `future`, `active`, `closed`.
              You can define multiple states separated by commas

        Returns:
            ResultList[Sprint]: List of sprints.
        """
        params = {}
        if state:
            params["state"] = state

        if extended is not None:
            DeprecationWarning("The `extended` argument is deprecated")

        return self._fetch_pages(
            Sprint,
            "values",
            f"board/{board_id}/sprint",
            startAt,
            maxResults,
            params,
            self.AGILE_BASE_URL,
        )

    def sprints_by_name(
        self, id: str | int, extended: bool = False, state: str | None = None
    ) -> dict[str, dict[str, Any]]:
        """Get a dictionary of sprint Resources where the name of the sprint is the key.

        Args:
            board_id (int): the board to get sprints from
            extended (bool): Deprecated.
            state (str): Filters results to sprints in specified states. Valid values: `future`, `active`, `closed`.
              You can define multiple states separated by commas

        Returns:
            Dict[str, Dict[str, Any]]: dictionary of sprints with the sprint name as key
        """
        sprints: dict[str, dict[str, Any]] = {}
        for s in self.sprints(id, extended=extended, state=state):
            if s.raw is None:
                raise JIRAError(f"A sprint on board id {id} has no data")
            if s.name not in sprints:
                sprints[s.name] = s.raw
            else:
                raise JIRAError(
                    f"There are multiple sprints defined with the name {s.name} on board id {id},\n"
                    f"returning a dict with sprint names as a key, assumes unique names for each sprint"
                )
        return sprints

    def update_sprint(
        self,
        id: str | int,
        name: str | None = None,
        startDate: Any | None = None,
        endDate: Any | None = None,
        state: str | None = None,
        goal: str | None = None,
    ) -> dict[str, Any]:
        """Updates the sprint with the given values.

        Args:
            id (Union[str, int]): The id of the sprint to update
            name (Optional[str]): The name to update your sprint to
            startDate (Optional[Any]): The start date for the sprint
            endDate (Optional[Any]): The start date for the sprint
            state: (Optional[str]): The state of the sprint
            goal: (Optional[str]): The goal of the sprint

        Returns:
            Dict[str, Any]
        """
        payload = {}
        if name:
            payload["name"] = name
        if startDate:
            payload["startDate"] = startDate
        if endDate:
            payload["endDate"] = endDate
        if state:
            payload["state"] = state
        if goal:
            payload["goal"] = goal

        url = self._get_url(f"sprint/{id}", base=self.AGILE_BASE_URL)
        r = self._session.put(url, data=json.dumps(payload))

        return json_loads(r)

    def incompletedIssuesEstimateSum(
        self, board_id: int | str, sprint_id: int | str
    ) -> float | None:
        """Return the summed estimate of the issues not completed in the sprint.

        The sum is in the board's estimation unit, so seconds for time estimates.

        Returns:
            Optional[float]: ``None`` when none of the issues has an estimate.
        """
        data: dict[str, Any] = self._get_json(
            f"rapid/charts/sprintreport?rapidViewId={board_id}&sprintId={sprint_id}",
            base=self.GREENHOPPER_BASE_URL,
        )
        return data["contents"]["issuesNotCompletedEstimateSum"].get("value")

    def removed_issues(self, board_id: int | str, sprint_id: int | str) -> list[Issue]:
        """Return the removed issues for the sprint.

        Returns:
            List[Issue]
        """
        r_json: dict[str, Any] = self._get_json(
            f"rapid/charts/sprintreport?rapidViewId={board_id}&sprintId={sprint_id}",
            base=self.GREENHOPPER_BASE_URL,
        )
        issues = [
            Issue(self._options, self._session, raw_issues_json)
            for raw_issues_json in r_json["contents"]["puntedIssues"]
        ]

        return issues

    def completed_issues(
        self, board_id: int | str, sprint_id: int | str
    ) -> list[Issue]:
        """Return the completed issues for the sprint.

        Returns:
            List[Issue]
        """
        r_json: dict[str, Any] = self._get_json(
            f"rapid/charts/sprintreport?rapidViewId={board_id}&sprintId={sprint_id}",
            base=self.GREENHOPPER_BASE_URL,
        )
        issues = [
            Issue(self._options, self._session, raw_issues_json)
            for raw_issues_json in r_json["contents"]["completedIssues"]
        ]

        return issues

    def removedIssuesEstimateSum(
        self, board_id: int | str, sprint_id: int | str
    ) -> float | None:
        """Return the summed estimate of the issues removed from the sprint.

        The sum is in the board's estimation unit, so seconds for time estimates.

        Returns:
            Optional[float]: ``None`` when none of the issues has an estimate.
        """
        data: dict[str, Any] = self._get_json(
            f"rapid/charts/sprintreport?rapidViewId={board_id}&sprintId={sprint_id}",
            base=self.GREENHOPPER_BASE_URL,
        )
        return data["contents"]["puntedIssuesEstimateSum"].get("value")

    # TODO(ssbarnea): remove sprint_info() method, sprint() method suit the convention more
    def sprint_info(self, board_id: int | str, sprint_id: int | str) -> dict[str, Any]:
        """Return the information about a sprint.

        Args:
            board_id (int | str): the board retrieving issues from. Deprecated and ignored.
            sprint_id (int | str): the sprint retrieving issues from

        Returns:
            Dict[str, Any]
        """
        sprint = Sprint(self._options, self._session)
        sprint.find(sprint_id)
        if sprint.raw is None:
            raise JIRAError(f"Sprint {sprint_id} has no data")
        return sprint.raw

    def sprint(self, id: int | str) -> Sprint:
        """Return the information about a sprint.

        Args:
            sprint_id (int): the sprint retrieving issues from

        Returns:
            Sprint
        """
        sprint = Sprint(self._options, self._session)
        sprint.find(id)
        return sprint

    # TODO(ssbarnea): remove this as we do have Board.delete()
    def delete_board(self, id: str | int) -> None:
        """Delete an agile board."""
        board = Board(self._options, self._session, raw={"id": id})
        board.delete()

    def create_board(
        self,
        name: str,
        filter_id: int | str,
        project_ids: str | None = None,
        preset: str = "scrum",
        location_type: Literal["user", "project"] = "user",
        location_id: str | None = None,
    ) -> Board:
        """Create a new board for the ``project_ids``.

        Args:
            name (str): name of the Board (<255 characters).
            filter_id (int | str): the Filter to use to create the Board.
              Note: if the user does not have the 'Create shared objects' permission and tries to create a shared board,
              a private board will be created instead (remember that board sharing depends on the filter sharing).
            project_ids (str): Deprecated. See location_id.
            preset (str): What preset/type to use for this Board, options: kanban, scrum, agility. (Default: "scrum")
            location_type (str): the location type. Available in Cloud. (Default: "user")
            location_id (Optional[str]):  aka ``projectKeyOrId``. The id of Project that the Board should be located under.
              Omit this for a 'user' location_type. Available in Cloud.

        Returns:
            Board: The newly created board
        """
        payload: dict[str, Any] = {}

        if project_ids is not None:
            DeprecationWarning(
                "project_ids is deprecated and ignored. "
                + "Use filter_id and location_id with `location_type='project'`"
            )

        if location_id is not None:
            location_id = self.project(location_id).id

        payload["name"] = name
        payload["filterId"] = filter_id
        payload["type"] = preset
        if self._is_cloud:
            payload["location"] = {"type": location_type}
            if location_type not in ("user",):
                payload["location"].update({"projectKeyOrId": location_id})

        url = self._get_url("board", base=self.AGILE_BASE_URL)
        r = self._session.post(url, data=json.dumps(payload))

        raw_issue_json = json_loads(r)
        return Board(self._options, self._session, raw=raw_issue_json)

    def create_sprint(
        self,
        name: str,
        board_id: int,
        startDate: Any | None = None,
        endDate: Any | None = None,
        goal: str | None = None,
    ) -> Sprint:
        """Create a new sprint for the ``board_id``.

        Args:
            name (str): Name of the sprint
            board_id (int): Which board the sprint should be assigned.
            startDate (Optional[Any]): Start date for the sprint.
            endDate (Optional[Any]): End date for the sprint.
            goal (Optional[str]): Goal for the sprint.

        Returns:
            Sprint: The newly created Sprint
        """
        payload: dict[str, Any] = {"name": name}
        if startDate:
            payload["startDate"] = startDate
        if endDate:
            payload["endDate"] = endDate
        if goal:
            payload["goal"] = goal

        raw_sprint_json: dict[str, Any]
        url = self._get_url("sprint", base=self.AGILE_BASE_URL)
        payload["originBoardId"] = board_id
        r = self._session.post(url, data=json.dumps(payload))
        raw_sprint_json = json_loads(r)

        return Sprint(self._options, self._session, raw=raw_sprint_json)

    def add_issues_to_sprint(
        self, sprint_id: int | str, issue_keys: list[str]
    ) -> Response:
        """Add the issues in ``issue_keys`` to the ``sprint_id``.

        The sprint must be started but not completed.

        If a sprint was completed, then have to also edit the history of the issue so that it was added to the sprint before it was
        completed, preferably before it started. A completed sprint's issues also all have a resolution set before the completion date.

        If a sprint was not started, then have to edit the marker and copy the rank of each issue too.

        Args:
            sprint_id (int | str): the sprint to add issues to
            issue_keys (List[str]): the issues to add to the sprint

        Returns:
            Response
        """
        url = self._get_url(f"sprint/{sprint_id}/issue", base=self.AGILE_BASE_URL)
        payload = {"issues": issue_keys}
        return self._session.post(url, data=json.dumps(payload))

    def add_issues_to_epic(
        self,
        epic_id: str,
        issue_keys: str | list[str],
        ignore_epics: bool | None = None,
    ) -> Response:
        """Add the issues in ``issue_keys`` to the ``epic_id``.

        Issues can only exist in one Epic!

        Args:
            epic_id (str): The ID for the epic where issues should be added.
            issue_keys (Union[str, List[str]]): The list (or comma separated str) of issues
              to add to the epic
            ignore_epics (bool): Deprecated.

        Returns:
            Response
        """
        data: dict[str, Any] = {}
        data["issues"] = (
            issue_keys.split(",") if isinstance(issue_keys, str) else list(issue_keys)
        )
        if ignore_epics is not None:
            DeprecationWarning("`ignore_epics` is Deprecated")
        url = self._get_url(f"epic/{epic_id}/issue", base=self.AGILE_BASE_URL)
        return self._session.post(url, data=json.dumps(data))

    def rank(
        self,
        issue: str,
        next_issue: str | None = None,
        prev_issue: str | None = None,
    ) -> Response:
        """Rank an issue before/after another using the default Ranking field, the one named 'Rank'.

        Pass only ONE of `next_issue` or `prev_issue`.

        Args:
            issue (str): issue key of the issue to be ranked before/after the second one.
            next_issue (str): issue key that the first issue is to be ranked before.
            prev_issue (str): issue key that the first issue is to be ranked after.

        Returns:
            Response
        """
        # TODO: Jira Agile API supports moving more than one issue.

        if next_issue is None and prev_issue is None:
            raise ValueError("One of 'next_issue' or 'prev_issue' must be specified")
        elif next_issue is not None and prev_issue is not None:
            raise ValueError(
                "Only one of 'next_issue' or 'prev_issue' may be specified"
            )
        if next_issue is not None:
            before_or_after = "Before"
            other_issue = next_issue
        elif prev_issue is not None:
            before_or_after = "After"
            other_issue = prev_issue

        if not self._rank:
            # cspell:ignore lexo
            for field in self.fields():
                if field["name"] == "Rank":
                    if (
                        field["schema"]["custom"]
                        == "com.pyxis.greenhopper.jira:gh-lexo-rank"
                    ):
                        self._rank = field["schema"]["customId"]
                        break
                    elif (
                        field["schema"]["custom"]
                        == "com.pyxis.greenhopper.jira:gh-global-rank"
                    ):
                        # Obsolete since Jira v6.3.13.1
                        self._rank = field["schema"]["customId"]

        url = self._get_url("issue/rank", base=self.AGILE_BASE_URL)
        payload = {
            "issues": [issue],
            f"rank{before_or_after}Issue": other_issue,
            "rankCustomFieldId": self._rank,
        }
        return self._session.put(url, data=json.dumps(payload))

    def move_to_backlog(self, issue_keys: list[str]) -> Response:
        """Move issues in ``issue_keys`` to the backlog, removing them from all sprints that have not been completed.

        Args:
            issue_keys (List[str]): the issues to move to the backlog

        Raises:
            JIRAError: If moving issues to backlog fails

        Returns:
            Response
        """
        url = self._get_url("backlog/issue", base=self.AGILE_BASE_URL)
        payload = {"issues": issue_keys}  # TODO: should be list of issues
        return self._session.post(url, data=json.dumps(payload))

    @translate_resource_args
    def pinned_comments(self, issue: str | int | Issue) -> list[PinnedComment]:
        """Get a list of pinned comment Resources of the issue provided.

        Args:
            issue (str | int | Issue): the issue ID or key to get the comments from

        Returns:
            List[PinnedComment]
        """
        r_json = self._get_json(f"issue/{issue}/pinned-comments", params={})

        pinned_comments = [
            PinnedComment(self._options, self._session, raw_comment_json)
            for raw_comment_json in r_json
        ]
        return pinned_comments

    @translate_resource_args
    def pin_comment(
        self, issue: str | int | Issue, comment: int | str, pin: bool
    ) -> Response:
        """Pin/Unpin a comment on the issue.

        Args:
          issue (str | int | Issue): the issue ID or key to get the comments from
          comment (Union[int, str]): the comment ID
          pin (bool): Pin (True) or Unpin (False)

        Returns:
          Response
        """
        url = self._get_url("issue/" + str(issue) + "/comment/" + str(comment) + "/pin")
        return self._session.put(url, data=str(pin).lower())
