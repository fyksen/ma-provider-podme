"""
Schibsted authentication for the PodMe provider.

Vendored from `podme-api` 1.4.3 (MIT, Bendik R. Brenne, https://github.com/bendikrb/podme_api):
the Schibsted OAuth/PKCE flow is the only part of that package this provider uses, and the
published package pins dependencies that clash with the Music Assistant server (it requires
``aiofiles<25`` where the server ships ``aiofiles==25.1.0``), which the community catalog's
dependency check refuses. Only what the provider needs is kept: the login flow, the token
refresh and the credentials round-trip. ``aiohttp``, ``yarl`` and ``mashumaro`` all ship with
the server, so this adds no requirement.

The MIT licence of the vendored code:

    Copyright (c) 2021 Bendik R. Brenne

    Permission is hereby granted, free of charge, to any person obtaining a copy
    of this software and associated documentation files (the "Software"), to deal
    in the Software without restriction, including without limitation the rights
    to use, copy, modify, merge, publish, distribute, sublicense, and/or sell
    copies of the Software, and to permit persons to whom the Software is
    furnished to do so, subject to the following conditions:

    The above copyright notice and this permission notice shall be included in all
    copies or substantial portions of the Software.

    THE SOFTWARE IS PROVIDED "AS IS", WITHOUT WARRANTY OF ANY KIND, EXPRESS OR
    IMPLIED, INCLUDING BUT NOT LIMITED TO THE WARRANTIES OF MERCHANTABILITY,
    FITNESS FOR A PARTICULAR PURPOSE AND NONINFRINGEMENT. IN NO EVENT SHALL THE
    AUTHORS OR COPYRIGHT HOLDERS BE LIABLE FOR ANY CLAIM, DAMAGES OR OTHER
    LIABILITY, WHETHER IN AN ACTION OF CONTRACT, TORT OR OTHERWISE, ARISING FROM,
    OUT OF OR IN CONNECTION WITH THE SOFTWARE OR THE USE OR OTHER DEALINGS IN THE
    SOFTWARE.
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import logging
import os
import secrets
import socket
from dataclasses import dataclass, field
from datetime import UTC, datetime
from enum import IntEnum
from http import HTTPStatus
from typing import Any, ClassVar, Self

import aiohttp
from aiohttp import ClientResponse, ClientSession
from aiohttp.hdrs import METH_GET, METH_POST
from mashumaro import field_options
from mashumaro.config import BaseConfig
from mashumaro.mixins.orjson import DataClassORJSONMixin
from yarl import URL

LOGGER = logging.getLogger(__name__)

# as podme_api/const.py: the auth endpoints are a browser flow, the data endpoints an
# app; the provider's own client sends the app user agent for the data calls
AUTH_USER_AGENT = "Mozilla/5.0 (X11; Ubuntu; Linux x86_64; rv:131.0) Gecko/20100101 Firefox/131.0"
BASE_URL = "https://podme.com"

DEFAULT_REQUEST_TIMEOUT = 15


class PodMeApiError(Exception):
    """Raised when the PodMe/Schibsted API answers with something unusable."""


class PodMeApiConnectionError(PodMeApiError):
    """Raised when the PodMe/Schibsted API cannot be reached."""


class PodMeApiConnectionTimeoutError(PodMeApiConnectionError):
    """Raised when a request to the PodMe/Schibsted API times out."""


class PodMeApiAuthenticationError(PodMeApiError):
    """Raised when PodMe/Schibsted rejects the credentials."""


class PodMeRegion(IntEnum):
    """The PodMe regions, whose catalogues and OAuth clients differ."""

    SE = 1
    NO = 2
    FI = 3
    DK = 4


AUTH_BASE_URL = {
    PodMeRegion.NO: "https://payment.schibsted.no",
    PodMeRegion.SE: "https://login.schibsted.com",
    PodMeRegion.FI: "https://login.schibsted.fi",
    PodMeRegion.DK: "https://login.schibsted.dk",
}
AUTH_CLIENT_ID = {
    PodMeRegion.NO: "62557b19f552881812b7431c",
    PodMeRegion.SE: "62557c04db3a6b00de7d7a53",
    # as upstream: the FI and DK client ids are Norway's, marked "TODO: Check" there
    PodMeRegion.FI: "62557b19f552881812b7431c",
    PodMeRegion.DK: "62557b19f552881812b7431c",
}


@dataclass
class PodMeUserCredentials:
    """The login details of a PodMe account."""

    email: str
    password: str


@dataclass
class _CredentialsMixin(DataClassORJSONMixin):
    """DataClassORJSONMixin with the settings podme_api's models use."""

    class Config(BaseConfig):
        """Serialize with the keys PodMe's own clients use."""

        omit_none = True
        allow_deserialization_not_by_alias = True


@dataclass
class SchibstedCredentials(_CredentialsMixin):
    """The Schibsted session of one account, serializable to JSON as podme_api stores it."""

    scope: str
    token_type: str
    access_token: str
    refresh_token: str
    expires_in: int
    id_token: str
    expiration_time: datetime = field(
        compare=False,
        metadata=field_options(
            deserialize=datetime.fromtimestamp,
            serialize=lambda value: int(datetime.timestamp(value)),
        ),
    )
    account_created: bool | None = field(
        default=None, metadata=field_options(alias="accountCreated")
    )
    email: str | None = None

    def is_expired(self) -> bool:
        """Return whether the access token has passed its expiration time."""
        return datetime.now(tz=UTC) > self.expiration_time.astimezone(tz=UTC)


@dataclass
class PodMeDefaultAuthClient:
    """
    The Schibsted login of a PodMe account.

    Performs the OAuth/PKCE authorization flow podme-api implements: the app client
    id of the account's region, a CSRF token from the login settings, the login form,
    the finalize step, and the token exchange with the code verifier. ``credentials``
    round-trips through JSON, so a stored session resumes without a new login, which
    Schibsted throttles.
    """

    user_credentials: PodMeUserCredentials
    session: ClientSession | None = None
    request_timeout: float = DEFAULT_REQUEST_TIMEOUT

    user_agent: str = AUTH_USER_AGENT
    device_data: ClassVar[dict[str, Any]] = {
        "platform": "Android",
        "userAgent": "Chrome",
        "userAgentVersion": "128.0.0.0",
        "hasLiedOs": "0",
        "hasLiedBrowser": "0",
        "fonts": [
            "Arial",
            "Courier",
            "Courier New",
            "Georgia",
            "Helvetica",
            "Monaco",
            "Palatino",
            "Tahoma",
            "Times",
            "Times New Roman",
            "Verdana",
        ],
        "plugins": [],
    }
    credentials: SchibstedCredentials | None = None
    region: PodMeRegion = PodMeRegion.NO

    _credentials: SchibstedCredentials | None = field(default=None, init=False)
    _close_session: bool = False

    def __post_init__(self) -> None:
        """Take over the credentials given at construction, if any."""
        if self.credentials is not None:
            self.set_credentials(self.credentials)

    @property
    def request_header(self) -> dict[str, str]:
        """Return the header an authorization request is sent with."""
        return {
            "Accept": "text/html",
            "User-Agent": self.user_agent,
            "Referer": BASE_URL,
        }

    @property
    def client_id(self) -> str:
        """Return the OAuth client id of the account's region."""
        return AUTH_CLIENT_ID[self.region]

    @property
    def base_url(self) -> URL:
        """Return the Schibsted login host of the account's region."""
        return URL(AUTH_BASE_URL[self.region])

    async def _request(
        self,
        uri: str,
        method: str = METH_GET,
        base_url: str | None = None,
        **kwargs: Any,
    ) -> ClientResponse:
        """
        Make one request to the Schibsted login host.

        :param uri: The URI for the endpoint, relative to the region's login host.
        :param method: The HTTP method to use.
        :param base_url: The base URL to use instead of the region's login host, for
            the redirects of the login flow.
        :raises PodMeApiConnectionTimeoutError: When the request times out.
        :raises PodMeApiConnectionError: When the API cannot be reached.
        """
        if base_url is None:
            base_url = str(self.base_url)
        url = URL(base_url).join(URL(uri))
        headers = {
            **self.request_header,
            **kwargs.get("headers", {}),
        }
        kwargs.update({"headers": headers})

        if self.session is None or self.session.closed:
            self.session = ClientSession()
            LOGGER.debug("New session created.")
            self._close_session = True

        LOGGER.debug("Executing %s request to %s.", method, url.with_query(kwargs.get("params")))
        try:
            async with asyncio.timeout(self.request_timeout):
                response = await self.session.request(method, url, **kwargs)
                response.raise_for_status()
        except TimeoutError as exception:
            raise PodMeApiConnectionTimeoutError(
                "Timeout occurred while trying to authorize with PodMe"
            ) from exception
        except aiohttp.ClientResponseError as exception:
            # 400 is how Schibsted's token endpoint says no: a wrong password ends
            # the flow here, and so does a revoked refresh token. A caller must be
            # able to tell a rejected sign-in from an unreachable host, which the
            # generic connection error below would hide.
            if exception.status in (
                HTTPStatus.BAD_REQUEST,
                HTTPStatus.UNAUTHORIZED,
                HTTPStatus.FORBIDDEN,
            ):
                raise PodMeApiAuthenticationError(
                    f"Schibsted refused the sign-in (HTTP {exception.status})"
                ) from exception
            msg = f"Error occurred while communicating with PodMe/Schibsted API: {exception}"
            raise PodMeApiConnectionError(msg) from exception
        except (aiohttp.ClientError, socket.gaierror) as exception:
            msg = f"Error occurred while communicating with PodMe/Schibsted API: {exception}"
            raise PodMeApiConnectionError(msg) from exception
        return response

    async def async_get_access_token(self) -> str:
        """
        Return a valid access token, logging in or refreshing as needed.

        :raises PodMeApiAuthenticationError: When no user credentials are given.
        """
        if not self._credentials:
            credentials = await self.authorize(self.user_credentials)
        elif self._credentials.is_expired():
            credentials = await self.refresh_token()
        else:
            credentials = self._credentials
        return credentials.access_token

    async def authorize(self, user_credentials: PodMeUserCredentials) -> SchibstedCredentials:
        """
        Log the account in and store the session this leads to.

        :param user_credentials: The account to log in.
        """
        code_verifier, code_challenge = _generate_pkce_pair()
        response = await self._request(
            "oauth/authorize",
            params={
                "client_id": self.client_id,
                "redirect_uri": f"pme.podme.{self.client_id}:/login",
                "response_type": "code",
                "scope": "openid offline_access",
                "state": hashlib.sha256(os.urandom(1024)).hexdigest(),
                "nonce": secrets.token_urlsafe(),
                "code_challenge": code_challenge,
                "code_challenge_method": "S256",
                "prompt": "select_account",
            },
            allow_redirects=False,
        )
        # login: step 1/3
        await self._request("", base_url=_location_of(response))
        # login: step 2/3
        response = await self._request(
            "authn/api/settings/csrf", params={"client_id": self.client_id}
        )
        csrf_token = (await response.json())["data"]["attributes"]["csrfToken"]

        # login: step 3/3
        response = await self._request(
            "authn/api/identity/login/",
            method=METH_POST,
            params={"client_id": self.client_id},
            headers={
                "X-CSRF-Token": csrf_token,
                "Accept": "application/json",
            },
            data={
                "username": user_credentials.email,
                "password": user_credentials.password,
                "remember": "true",
                "deviceData": json.dumps(self.device_data),
            },
        )
        login_response = await response.json()
        LOGGER.debug("Login response: %s", login_response)

        # finalize login
        response = await self._request(
            "authn/identity/finish/",
            method=METH_POST,
            params={"client_id": self.client_id},
            headers={"Content-Type": "application/x-www-form-urlencoded"},
            data={
                "deviceData": json.dumps(self.device_data),
                "remember": "true",
                "_csrf": csrf_token,
                "redirectToAccountPage": "",
            },
            allow_redirects=False,
        )

        # follow the redirect manually
        response = await self._request("", base_url=_location_of(response), allow_redirects=False)
        code = URL(_location_of(response)).query.get("code")

        # exchange the authorization code for tokens
        response = await self._request(
            "oauth/token",
            method=METH_POST,
            headers={
                "X-OIDC": "v1",
                "X-Region": self.region.name,
            },
            data={
                "client_id": self.client_id,
                "grant_type": "authorization_code",
                "code": code,
                "redirect_uri": f"pme.podme.{self.client_id}:/login",
                "code_verifier": code_verifier,
            },
            allow_redirects=False,
        )
        jwt_cred = await response.json()
        jwt_cred["expiration_time"] = int(datetime.now(tz=UTC).timestamp() + jwt_cred["expires_in"])
        self.set_credentials(jwt_cred)

        LOGGER.debug("Login successful")

        await self.close()
        assert self._credentials is not None
        return self._credentials

    async def refresh_token(self) -> SchibstedCredentials:
        """Refresh the access token of the stored session and store the new one."""
        credentials = self._credentials
        assert credentials is not None

        response = await self._request(
            "oauth/token",
            method=METH_POST,
            headers={
                "Host": self.base_url.host or "",
                "Content-Type": "application/x-www-form-urlencoded",
                "User-Agent": (
                    "AccountSDKAndroidWeb/6.4.0 "
                    "(Linux; Android 15; API 35; Google; sdk_gphone64_arm64)"
                ),
                "X-OIDC": "v1",
                "X-Region": self.region.name,
            },
            data={
                "client_id": self.client_id,
                "grant_type": "refresh_token",
                "refresh_token": credentials.refresh_token,
            },
            allow_redirects=False,
        )
        refreshed_credentials = await response.json()
        refreshed_credentials["expiration_time"] = int(
            datetime.now(tz=UTC).timestamp() + refreshed_credentials["expires_in"]
        )
        self.set_credentials(
            SchibstedCredentials.from_dict(
                {
                    **credentials.to_dict(),
                    **refreshed_credentials,
                }
            )
        )

        LOGGER.debug("Refresh token successful")

        await self.close()
        assert self._credentials is not None
        return self._credentials

    def get_credentials(self) -> dict[str, Any] | None:
        """Return the current credentials as a dictionary, or None when there are none."""
        if self._credentials is not None:
            return self._credentials.to_dict()
        return None

    def set_credentials(self, credentials: SchibstedCredentials | dict[str, Any] | str) -> None:
        """
        Set the credentials, from an object, a dictionary or JSON.

        :param credentials: The credentials to set, in any of the stored shapes.
        """
        if isinstance(credentials, SchibstedCredentials):
            self._credentials = credentials
        elif isinstance(credentials, dict):
            self._credentials = SchibstedCredentials.from_dict(credentials)
        else:
            self._credentials = SchibstedCredentials.from_json(credentials)

    def invalidate_credentials(self) -> None:
        """Invalidate the current credentials, so the next call logs in again."""
        self._credentials = None

    async def close(self) -> None:
        """Close the client session when this client created it."""
        if self.session and self._close_session:
            await self.session.close()

    async def __aenter__(self) -> Self:
        """Return the client for its async context."""
        return self

    async def __aexit__(self, *_exc_info: object) -> None:
        """Close the client session when leaving its async context."""
        await self.close()


def _location_of(response: ClientResponse) -> str:
    """Return the Location header of a login response, which every step of the flow sets."""
    location = response.headers.get("Location")
    if location is None:
        msg = f"Schibsted sent no Location header for {response.url}"
        raise PodMeApiError(msg)
    return location


def _generate_pkce_pair(code_verifier_length: int = 128) -> tuple[str, str]:
    """
    Return a random PKCE code verifier and its S256 challenge.

    As pkce.generate_pkce_pair (MIT, https://pypi.org/project/pkce/), which the
    vendored podme-api used: a random url-safe verifier of the given length, and
    the unpadded base64url of its SHA-256 digest.

    :param code_verifier_length: Length of the verifier, 43 to 128.
    """
    if not 43 <= code_verifier_length <= 128:
        msg = "the PKCE code verifier length must be between 43 and 128"
        raise ValueError(msg)
    code_verifier = secrets.token_urlsafe(96)[:code_verifier_length]
    hashed = hashlib.sha256(code_verifier.encode("ascii")).digest()
    code_challenge = base64.urlsafe_b64encode(hashed).decode("ascii")[:-1]
    return code_verifier, code_challenge
