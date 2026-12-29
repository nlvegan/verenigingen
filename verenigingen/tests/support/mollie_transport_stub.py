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
    """Serve ``answers`` ({resource: [items]}) until the test ends; return the list of requested paths."""
    requested_paths = []

    def answer(adapter, request, **kwargs):
        path = urlsplit(request.url).path
        requested_paths.append(path)
        resource = path.rsplit("/", 1)[-1]
        items = answers[resource]
        response = requests.Response()
        response.status_code = 200
        response.url = request.url
        response.request = request
        response.headers["Content-Type"] = "application/hal+json"
        response._content = json.dumps(
            {"_embedded": {resource: items}, "count": len(items), "_links": {"next": None}}
        ).encode()
        return response

    transport = patch.object(HTTPAdapter, "send", answer)
    transport.start()
    test_case.addCleanup(transport.stop)
    return requested_paths
