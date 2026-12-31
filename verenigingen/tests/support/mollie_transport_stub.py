"""Answer Mollie list calls from memory, below every ``requests`` session (#4009).

A stubbed client class cannot show which endpoint would have been asked, and misses a client the
code under test builds itself. This replaces ``HTTPAdapter.send``, so nothing leaves the process.
"""

import json
from unittest.mock import patch
from urllib.parse import urlsplit

import requests
from requests.adapters import HTTPAdapter


def stub_mollie_transport(test_case, answers):
    """Serve ``answers`` until the test ends; return the list of requested paths.

    ``answers`` maps the last part of the path to a list of items (one complete page), or to a
    function of the request that raises or returns ``(status_code, body)``: a dict is sent as JSON,
    a string as HTML (#4776).
    """
    requested_paths = []

    def answer(adapter, request, **kwargs):
        path = urlsplit(request.url).path
        requested_paths.append(path)
        resource = path.rsplit("/", 1)[-1]
        content_type = "application/hal+json"
        if callable(answers[resource]):
            status_code, body = answers[resource](request)
            if isinstance(body, str):
                content_type = "text/html"
        else:
            items = answers[resource]
            status_code = 200
            body = {"_embedded": {resource: items}, "count": len(items), "_links": {"next": None}}
        response = requests.Response()
        response.status_code = status_code
        response.url = request.url
        response.request = request
        response.headers["Content-Type"] = content_type
        response._content = (body if isinstance(body, str) else json.dumps(body)).encode()
        return response

    transport = patch.object(HTTPAdapter, "send", answer)
    transport.start()
    test_case.addCleanup(transport.stop)
    return requested_paths
