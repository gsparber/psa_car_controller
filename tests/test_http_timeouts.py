"""Every HTTP call has a timeout: one that never answers must not hold a thread, a job or a lock forever."""
import ast
import pathlib
import unittest
from unittest.mock import patch

from requests import Response

from psa_car_controller.psa import oauth2_client
from tests.test_refresh_token_kept import get_manager

PACKAGE = pathlib.Path(oauth2_client.__file__).parents[1]
HTTP_METHODS = {"get", "post", "put", "delete", "patch", "head", "request"}


def calls_without_timeout():
    found = []
    for path in PACKAGE.rglob("*.py"):
        if "connected_car_api" in path.parts:  # generated, its calls go through oauth.py, which sets one
            continue
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            if not (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
                    and node.func.attr in HTTP_METHODS and isinstance(node.func.value, ast.Name)
                    and node.func.value.id == "requests"):
                continue
            if not any(keyword.arg in ("timeout", None) for keyword in node.keywords):
                found.append(f"{path.relative_to(PACKAGE)}:{node.lineno}")
    return found


class TestTimeouts(unittest.TestCase):
    def test_no_requests_call_without_timeout(self):
        self.assertEqual([], calls_without_timeout())

    def test_token_request_has_one(self):
        manager = get_manager()
        answer = Response()
        answer.status_code = 200
        answer._content = b'{"access_token": "new", "refresh_token": "next", "expires_in": 3600}'
        with patch.object(oauth2_client.requests, "post", return_value=answer) as post:
            manager._token_request({"grant_type": "refresh_token", "refresh_token": "x"}, True)
        self.assertEqual(oauth2_client.TOKEN_TIMEOUT_IN_S, post.call_args.kwargs["timeout"])


if __name__ == '__main__':
    unittest.main()
