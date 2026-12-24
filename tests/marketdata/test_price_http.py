"""The display-price HTTP client reaches only the public price endpoints (hard rule 5)."""

from __future__ import annotations

import json

import httpx
import pytest

from polymake.marketdata.price_http import DisallowedUrl, PriceReply, PublicPriceHttp

GAMMA = "https://gamma-api.polymarket.com"
CLOB = "https://clob.polymarket.com"


def client(sent: list[httpx.Request], status: int = 200) -> PublicPriceHttp:
    def handle(request: httpx.Request) -> httpx.Response:
        sent.append(request)
        headers = {"Location": f"{CLOB}/order"} if status == 302 else {}
        headers["Set-Cookie"] = "__cf_bm=abc; Domain=.polymarket.com; Path=/; Secure"
        return httpx.Response(status, text='{"ok": 1}', headers=headers)

    return PublicPriceHttp(transport=httpx.MockTransport(handle))


async def test_allowed_calls_are_sent_with_a_generic_client() -> None:
    sent: list[httpx.Request] = []
    http = client(sent)
    try:
        params = [("condition_ids", "0xa"), ("condition_ids", "0xb"), ("closed", "any")]
        assert await http.get(f"{GAMMA}/markets", params) == PriceReply(200, '{"ok": 1}')
        await http.get(f"{CLOB}/midpoint", [("token_id", "7")])
        await http.post(f"{CLOB}/midpoints", [{"token_id": "7"}])
        await http.get(f"{GAMMA}/markets", [])
    finally:
        await http.aclose()
    assert [(r.method, str(r.url)) for r in sent] == [
        ("GET", f"{GAMMA}/markets?condition_ids=0xa&condition_ids=0xb&closed=any"),
        ("GET", f"{CLOB}/midpoint?token_id=7"),
        ("POST", f"{CLOB}/midpoints"),
        ("GET", f"{GAMMA}/markets"),
    ]
    assert json.loads(sent[2].content) == [{"token_id": "7"}]
    for r in sent:
        assert r.headers["User-Agent"].startswith("polymake/")
        # every reply sets a cookie; none is ever sent back
        assert "Authorization" not in r.headers and "Cookie" not in r.headers


async def test_a_redirect_is_returned_not_followed() -> None:
    sent: list[httpx.Request] = []
    http = client(sent, status=302)
    try:
        reply = await http.get(f"{CLOB}/midpoint", [("token_id", "7")])
    finally:
        await http.aclose()
    assert (reply.status, len(sent)) == (302, 1)


@pytest.mark.parametrize(
    ("method", "url"),
    [
        ("POST", f"{CLOB}/order"),
        ("GET", f"{CLOB}/book"),
        ("GET", f"{CLOB}/data/orders"),
        ("POST", f"{CLOB}/midpoint"),
        ("GET", f"{CLOB}/midpoints"),
        ("POST", f"{GAMMA}/markets"),
        ("GET", f"{GAMMA}/events"),
        ("GET", f"{GAMMA}/markets?closed=any"),
        ("GET", "http://gamma-api.polymarket.com/markets"),
        ("GET", "https://gamma-api.polymarket.com.evil.example/markets"),
        ("GET", "https://data-api.polymarket.com/positions"),
    ],
)
async def test_any_other_url_raises_before_a_request(method: str, url: str) -> None:
    sent: list[httpx.Request] = []
    http = client(sent)
    try:
        with pytest.raises(DisallowedUrl):
            if method == "GET":
                await http.get(url, [])
            else:
                await http.post(url, [])
    finally:
        await http.aclose()
    assert sent == []
