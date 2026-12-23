import sys

import httpx

from app.v2.worker import main

origin = httpx.URL(sys.argv[1])
assert origin.host == "127.0.0.1"
send = httpx.HTTPTransport.handle_request


def local_request(transport, request):
    assert request.url.host == "data.inpe.br"
    target = origin.copy_with(raw_path=request.url.raw_path)
    return send(transport, httpx.Request(request.method, target, headers=request.headers))


httpx.HTTPTransport.handle_request = local_request
main()
