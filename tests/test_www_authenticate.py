"""An expired access token is recognized by the WWW-Authenticate header of the 401 (upstream #1323).

The gateway stopped sending the body {"moreInformation": "Token is invalid"}. Its 401 now says
"Cannot pass the security checks…", only the header tells the token expired:
    WWW-Authenticate: Bearer error='invalid_token'
The answers below go through the real HTTP stacks (requests and urllib3), headers included.
"""
import io
import unittest
from unittest.mock import patch

import urllib3
from requests import Request
from requests.adapters import HTTPAdapter

from psa_car_controller.psa.connected_car_api.rest import ApiException
from psa_car_controller.psa.oauth import (Oauth2PSACCApiConfig, OauthAPIClient, OpenIdCredentialManager,
                                          invalid_token_challenge, rejects_access_token)
from tests.test_token_refresh import get_manager, new_tokens, unlimited

GATEWAY_401_BODY = (b'{"httpCode":"401","httpMessage":"Unauthorized","moreInformation":'
                    b'"Cannot pass the security checks that are required by the target API or operation, '
                    b'Enable debug headers for more details."}')
INVALID_TOKEN = {"WWW-Authenticate": "Bearer error='invalid_token'", "Content-Type": "application/json"}


def rest_client(manager) -> OauthAPIClient:
    # like PSAClient.api(): the configuration has the access token, a 401 refreshes through the manager
    config = Oauth2PSACCApiConfig()
    config.access_token = manager.access_token

    def refresh(rejected_access_token):
        if not manager.refresh_token_now(rejected_access_token):
            return False
        config.access_token = manager.access_token
        return True
    config.set_refresh_callback(refresh)
    return OauthAPIClient(config)


def raw_answer(status: int, headers: dict, body: bytes, reason=None) -> urllib3.HTTPResponse:
    return urllib3.HTTPResponse(body=io.BytesIO(body), headers=headers, status=status, reason=reason,
                                preload_content=False)


class GatewayAdapter(HTTPAdapter):
    """Answers requests like the gateway: the 401 of an expired token to the old access token."""

    def __init__(self, headers, body=GATEWAY_401_BODY):
        super().__init__()
        self.headers = headers
        self.body = body
        self.sent_tokens = []

    def send(self, request, *_args, **_kwargs):  # pylint: disable=arguments-differ
        token = request.headers["Authorization"][len("Bearer "):]
        self.sent_tokens.append(token)
        if token == "old-access-token":
            raw = raw_answer(401, self.headers, self.body, "Unauthorized")
        else:
            raw = raw_answer(200, {"Content-Type": "application/json"}, b"[]", "OK")
        return self.build_response(request, raw)


class TestChallenge(unittest.TestCase):
    def test_recognized(self):
        for header in ("Bearer error='invalid_token'", 'Bearer realm="psa", error="invalid_token", '
                       'error_description="The access token expired"', "bearer ERROR=invalid_token"):
            with self.subTest(header):
                self.assertTrue(invalid_token_challenge({"WWW-Authenticate": header}))

    def test_other_challenges(self):
        for headers in (None,
                        {},
                        {"WWW-Authenticate": "Bearer"},
                        {"WWW-Authenticate": "Bearer error='invalid_request'"},
                        {"WWW-Authenticate": "Bearer error='invalid_token_type'"},
                        {"X-Other": "invalid_token"}):
            with self.subTest(headers):
                self.assertFalse(invalid_token_challenge(headers))

    def test_rest_errors_worth_a_refresh(self):
        self.assertTrue(rejects_access_token(ApiException(status=401, reason=None)))
        self.assertTrue(rejects_access_token(ApiException(status=401, reason="Unauthorized")))
        self.assertFalse(rejects_access_token(ApiException(status=403, reason="Unauthorized")))
        self.assertFalse(rejects_access_token(ApiException(status=500, reason="Internal Server Error")))
        forbidden = ApiException(http_resp=_RestAnswer(raw_answer(403, INVALID_TOKEN, GATEWAY_401_BODY)))
        self.assertTrue(rejects_access_token(forbidden))


class _RestAnswer:  # pylint: disable=too-few-public-methods
    """What RESTClientObject hands ApiException, with the urllib3 headers."""

    def __init__(self, raw: urllib3.HTTPResponse):
        self.status = raw.status
        self.reason = raw.reason
        self.data = raw.read()
        self.headers = raw.headers

    def getheaders(self):
        return self.headers


class TestManagerRequest(unittest.TestCase):
    """manager.get/post, used by the remote client and the car associations."""

    def request(self, headers, body=GATEWAY_401_BODY):
        manager = get_manager()
        adapter = GatewayAdapter(headers, body)
        manager._get_session().mount("https://", adapter)
        with unlimited(manager), patch.object(manager, "_refresh_token", side_effect=new_tokens(manager)) as refresh:
            response = manager.get("https://api.invalid/user/vehicles")
        return response, adapter.sent_tokens, refresh, manager

    def test_the_header_refreshes_and_sends_again(self):
        response, sent, refresh, manager = self.request(INVALID_TOKEN)
        self.assertEqual(200, response.status_code)
        self.assertEqual(["old-access-token", "new-access-token"], sent)
        refresh.assert_called_once()
        self.assertEqual("new-refresh-token", manager.refresh_token)

    def test_the_old_body_still_refreshes(self):
        response, sent, refresh, _ = self.request({"Content-Type": "application/json"},
                                                  b'{"moreInformation": "Token is invalid"}')
        self.assertEqual(200, response.status_code)
        self.assertEqual(["old-access-token", "new-access-token"], sent)
        refresh.assert_called_once()

    def test_another_401_isnt_an_expired_token(self):
        response, sent, refresh, _ = self.request({"Content-Type": "application/json"})
        self.assertEqual(401, response.status_code)
        self.assertEqual(["old-access-token"], sent)
        refresh.assert_not_called()

    def test_only_a_401(self):
        request = Request("GET", "https://api.invalid/user/vehicles").prepare()
        response = GatewayAdapter(INVALID_TOKEN).build_response(request, raw_answer(200, INVALID_TOKEN, b"{}", "OK"))
        self.assertFalse(OpenIdCredentialManager._is_token_expired(response))


class TestRestRequest(unittest.TestCase):
    """The generated REST client (VehiclesApi): urllib3, its errors are ApiException."""

    def call(self, first_answer: urllib3.HTTPResponse):
        manager = get_manager()
        api_client = rest_client(manager)
        sent = []

        def pool_request(_method, _url, **kwargs):
            sent.append(kwargs["headers"].get("Authorization"))
            if len(sent) == 1:
                return first_answer
            return raw_answer(200, {"Content-Type": "application/json"}, b"{}", "OK")

        with unlimited(manager), patch.object(manager, "_refresh_token", side_effect=new_tokens(manager)) as refresh, \
                patch.object(api_client.rest_client.pool_manager, "request", side_effect=pool_request):
            api_client.call_api("/user/vehicles", "GET", auth_settings=["Vehicle_auth"],
                                _return_http_data_only=True, _preload_content=False)
        return sent, refresh

    def test_the_gateway_401_refreshes_and_sends_again(self):
        sent, refresh = self.call(raw_answer(401, INVALID_TOKEN, GATEWAY_401_BODY, "Unauthorized"))
        refresh.assert_called_once()
        self.assertEqual(2, len(sent))
        self.assertNotEqual(sent[0], sent[1])
        self.assertIn("new-access-token", sent[1])

    def test_without_a_reason_phrase(self):
        # HTTP/2 and some proxies send none: the status number counts
        sent, refresh = self.call(raw_answer(401, INVALID_TOKEN, GATEWAY_401_BODY, None))
        refresh.assert_called_once()
        self.assertIn("new-access-token", sent[1])

    def test_another_error_isnt_retried(self):
        manager = get_manager()
        api_client = rest_client(manager)
        with patch.object(manager, "_refresh_token") as refresh, \
                patch.object(api_client.rest_client.pool_manager, "request",
                             return_value=raw_answer(403, {"Content-Type": "application/json"}, b"{}",
                                                     "Unauthorized")):
            with self.assertRaises(ApiException) as error:
                api_client.call_api("/user/vehicles", "GET", auth_settings=["Vehicle_auth"])
        self.assertEqual(403, error.exception.status)
        refresh.assert_not_called()
