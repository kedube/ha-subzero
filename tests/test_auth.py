"""Exercise B2C's form journey and browser-compatible cookies."""

import hashlib
import json
from base64 import urlsafe_b64encode
from urllib.parse import urlencode

import aiohttp
import pytest
from aiohttp import web
from homeassistant.helpers.aiohttp_client import async_create_clientsession, async_get_clientsession

from custom_components.subzero import auth


@pytest.fixture
async def login_client():
    async with (
        aiohttp.ClientSession(
            cookie_jar=aiohttp.CookieJar(quote_cookie=False, unsafe=True)
        ) as session,
        aiohttp.ClientSession() as token_session,
    ):
        yield auth.SubZeroLogin(session, token_session)


@pytest.fixture
async def login_server(aiohttp_server, monkeypatch, socket_enabled):
    journey = {
        "failure": None,
        "form_accepted": False,
        "exchanged": False,
        "requests": [],
        "captcha_required": True,
        "call_polls": 0,
        "call_poll_statuses": ["449", "200"],
        "phone_numbers": [{"Id": 1, "MaskedNumber": "XXX-XXX-4550"}],
    }

    @web.middleware
    async def record_headers(request, handler):
        journey["requests"].append((request.path, request.headers.copy()))
        if journey.get("response_path") == request.path:
            return web.Response(text=journey["response_body"], status=journey["response_status"])
        return await handler(request)

    async def start(request):
        raise web.HTTPFound("/authorize?" + request.query_string)

    async def authorize(request):
        journey.update(request.query)
        journey["authorize_url"] = str(request.url)
        settings = {
            "api": "CombinedSigninAndSignup",
            "hosts": {"tenant": "/policy", "policy": "test-policy"},
            "csrf": "test-csrf",
            "transId": "test-transaction",
        }
        response = web.Response(text="SETTINGS = " + json.dumps(settings) + ";")
        response.headers.add("Set-Cookie", "x-ms-cpim-csrf=abc==; Path=/")
        return response

    async def form(request):
        assert request.headers["X-CSRF-TOKEN"] == "test-csrf"
        assert request.headers["Referer"] == journey["authorize_url"]
        assert "x-ms-cpim-csrf=abc==" in request.headers["Cookie"]
        assert 'x-ms-cpim-csrf="' not in request.headers["Cookie"]
        assert request.query == {"tx": "test-transaction", "p": "test-policy"}
        data = await request.post()
        assert data["signInName"] == "owner@example.test"
        assert data["password"] == "test-only-password"
        journey["form_accepted"] = True
        status = "400" if journey["failure"] == "password" else "200"
        return web.Response(text=json.dumps({"status": status}), content_type="text/json")

    async def confirmed(request):
        assert journey["form_accepted"]
        if journey["failure"] == "mfa":
            return web.Response(text='SETTINGS = {"api":"SelfAsserted"};')
        if journey["failure"] == "phonefactor":
            settings = {
                "api": "Phonefactor",
                "hosts": {"tenant": "/policy", "policy": "test-policy"},
                "csrf": "mfa-csrf",
                "transId": "mfa-transaction",
                "config": {
                    "enableCaptchaChallenge": str(journey["captcha_required"]).lower(),
                    "pollIntervalInMilliseconds": "0",
                    "pollLimit": "2",
                },
            }
            uv_phone = {"PhoneNumbers": journey["phone_numbers"]}
            return web.Response(
                text=f"SETTINGS = {json.dumps(settings)}; UV_PHONE = {json.dumps(uv_phone)};"
            )
        state = "wrong-state" if journey["failure"] == "state" else journey["state"]
        raise web.HTTPFound(auth.REDIRECT_URI + "?" + urlencode({"state": state, "code": "code"}))

    async def get_captcha(request):
        assert request.headers["X-CSRF-TOKEN"] == "mfa-csrf"
        assert "Origin" not in request.headers
        assert request.query == {
            "tx": "mfa-transaction",
            "p": "test-policy",
            "challengeType": "Visual",
        }
        return web.json_response(
            {
                "status": "200",
                "challengeId": "challenge-1",
                "challengeString": "data:image/png;base64,iVBORw0KGgo=",
                "azureregion": "SouthCentralUS",
            }
        )

    async def verify_captcha(request):
        assert request.headers["X-CSRF-TOKEN"] == "mfa-csrf"
        assert request.headers["Origin"] == auth.LOGIN_ORIGIN
        assert request.query == {"tx": "mfa-transaction", "p": "test-policy"}
        data = await request.post()
        assert data["challengeId"] == "challenge-1"
        assert data["challengeType"] == "Visual"
        solved = data["captchaEntered"] == "ABCD"
        return web.json_response(
            {
                "status": "200",
                "challengeId": "challenge-1",
                "isCaptchaSolved": "True" if solved else "False",
                "reason": "Solved" if solved else "WrongAnswer",
            }
        )

    async def phonefactor_verify(request):
        assert request.headers["X-CSRF-TOKEN"] == "mfa-csrf"
        assert request.headers["Origin"] == auth.LOGIN_ORIGIN
        assert request.query == {"tx": "mfa-transaction", "p": "test-policy"}
        data = await request.post()
        if data["request_type"] == "VERIFICATION_REQUEST":
            assert data["id"] == "1"
            assert data["auth_type"] in ("onewaysms", "dialphone")
            journey["mfa_requested"] = data["auth_type"]
            return web.json_response({"status": journey.get("verify_request_status", "200")})
        assert data["request_type"] == "VALIDATION_REQUEST"
        if "verification_code" in data:
            if data["verification_code"] != "123456":
                return web.json_response({"status": "449"})
            journey["mfa_validated"] = True
            return web.json_response({"status": "200"})
        polls = journey["call_polls"] + 1
        journey["call_polls"] = polls
        statuses = journey["call_poll_statuses"]
        status = statuses[min(polls - 1, len(statuses) - 1)]
        if status == "200":
            journey["mfa_validated"] = True
        return web.json_response({"status": status})

    async def phonefactor_confirmed(request):
        assert journey.get("mfa_validated")
        assert request.query == {
            "csrf_token": "mfa-csrf",
            "tx": "mfa-transaction",
            "p": "test-policy",
        }
        raise web.HTTPFound(
            auth.REDIRECT_URI + "?" + urlencode({"state": journey["state"], "code": "code"})
        )

    async def token(request):
        data = await request.post()
        challenge = (
            urlsafe_b64encode(hashlib.sha256(data["code_verifier"].encode()).digest())
            .decode()
            .rstrip("=")
        )
        assert journey["code_challenge"] == challenge
        assert journey["code_challenge_method"] == "S256"
        assert data["redirect_uri"] == auth.REDIRECT_URI
        journey["exchanged"] = True
        return web.json_response(
            {"id_token": "test-id", "access_token": "test-access", "refresh_token": "test-refresh"}
        )

    app = web.Application(middlewares=[record_headers])
    app.router.add_get("/start", start)
    app.router.add_get("/authorize", authorize)
    app.router.add_post("/policy/SelfAsserted", form)
    app.router.add_get("/policy/api/CombinedSigninAndSignup/confirmed", confirmed)
    app.router.add_get(
        "/policy/SelfAsserted/DisplayControlAction/vbeta/captchaControlChallengeCode/GetChallenge",
        get_captcha,
    )
    app.router.add_post(
        "/policy/SelfAsserted/DisplayControlAction/vbeta/"
        "captchaControlChallengeCode/VerifyChallenge",
        verify_captcha,
    )
    app.router.add_post("/policy/Phonefactor/verify", phonefactor_verify)
    app.router.add_get("/policy/api/Phonefactor/confirmed", phonefactor_confirmed)
    app.router.add_post("/token", token)
    server = await aiohttp_server(app)
    origin = str(server.make_url("/")).rstrip("/")
    monkeypatch.setattr(auth, "LOGIN_ORIGIN", origin)
    monkeypatch.setattr(auth, "AUTHORIZE_URL", origin + "/authorize")
    monkeypatch.setattr(auth, "TOKEN_URL", origin + "/token")
    return journey


async def test_password_login_through_the_b2c_form(login_server, login_client):
    tokens = await login_client.login("owner@example.test", "test-only-password")
    assert tokens["refresh_token"] == "test-refresh"
    assert login_server["exchanged"]
    assert "password" not in tokens


async def test_login_headers_override_home_assistant_through_redirects(
    hass, login_server, monkeypatch
):
    monkeypatch.setattr(auth, "AUTHORIZE_URL", auth.LOGIN_ORIGIN + "/start")
    session = async_create_clientsession(
        hass, cookie_jar=aiohttp.CookieJar(quote_cookie=False, unsafe=True)
    )
    token_session = async_get_clientsession(hass)
    original_headers = dict(session.headers)
    original_token_headers = dict(token_session.headers)
    await auth.SubZeroLogin(session, token_session).login(
        "owner@example.test", "test-only-password"
    )
    assert dict(session.headers) == original_headers
    assert dict(token_session.headers) == original_token_headers
    browser_paths = [
        "/start",
        "/authorize",
        "/policy/SelfAsserted",
        "/policy/api/CombinedSigninAndSignup/confirmed",
    ]
    assert [path for path, _ in login_server["requests"]] == [*browser_paths, "/token"]
    for path, headers in login_server["requests"]:
        if path in browser_paths:
            assert headers.getall("User-Agent") == [
                "Mozilla/5.0 (Linux; Android 10; K) AppleWebKit/537.36 "
                "(KHTML, like Gecko) Chrome/153.0.0.0 Mobile Safari/537.36"
            ]
            assert headers["Accept-Language"] == "en-US,en;q=0.9"
        else:
            assert headers.getall("User-Agent") == [
                "Dalvik/2.1.0 (Linux; U; Android 16; Pixel 9 Build/BP2A.250605.031.A2)"
            ]
            assert headers["Accept"] == "application/json"
            assert headers["Accept-Encoding"] == "gzip"
            assert "Cookie" not in headers
            assert "X-CSRF-TOKEN" not in headers
        assert not {"Authorization", "Userid", "Ocp-Apim-Subscription-Key"} & headers.keys()


@pytest.mark.parametrize(
    ("failure", "exception"),
    [
        ("password", auth.InvalidAuth),
        ("mfa", auth.LoginChallenge),
        ("state", auth.LoginError),
    ],
)
async def test_rejects_failed_login(login_server, login_client, failure, exception):
    login_server["failure"] = failure
    with pytest.raises(exception):
        await login_client.login("owner@example.test", "test-only-password")
    assert login_server["form_accepted"]
    assert not login_server["exchanged"]


async def test_rejects_external_redirect_without_requesting_it(login_client):
    with pytest.raises(auth.LoginError, match="unsupported sign-in provider"):
        await login_client._navigate("https://unexpected.example.test/login")


@pytest.mark.parametrize(
    ("path", "body", "status"),
    [
        ("/authorize", 'SETTINGS = {"api":"CombinedSigninAndSignup"};', 200),
        ("/token", "<html>Temporarily unavailable</html>", 200),
        ("/token", "Service unavailable", 503),
    ],
)
async def test_bad_login_responses_report_connection_failure(
    login_server, login_client, path, body, status
):
    login_server.update(response_path=path, response_body=body, response_status=status)
    with pytest.raises(auth.LoginError) as error:
        await login_client.login("owner@example.test", "test-only-password")
    assert type(error.value) is auth.LoginError


@pytest.mark.parametrize(
    ("path", "body", "status"),
    [
        ("/authorize", "Too many requests", 429),
        ("/policy/SelfAsserted", "Too many requests", 429),
        ("/policy/SelfAsserted", '{"status": "429"}', 200),
        ("/policy/SelfAsserted", '{"status": 429}', 200),
        ("/policy/api/CombinedSigninAndSignup/confirmed", "Too many requests", 429),
        ("/token", "Too many requests", 429),
    ],
)
async def test_a_rate_limit_at_any_sign_in_step_says_to_wait(
    login_server, login_client, path, body, status
):
    """Each step can be limited, not only phone verification, as orienw/ha-subzero found."""
    login_server.update(response_path=path, response_body=body, response_status=status)
    with pytest.raises(auth.LoginRateLimited, match="limited sign-in requests"):
        await login_client.login("owner@example.test", "test-only-password")
    assert not login_server["exchanged"]


async def test_phonefactor_sms_login_with_captcha(login_server, login_client):
    login_server["failure"] = "phonefactor"
    with pytest.raises(auth.LoginChallenge):
        await login_client.login("owner@example.test", "test-only-password")
    assert login_client.is_phonefactor_challenge
    assert login_client.masked_phone == "XXX-XXX-4550"
    assert login_client.captcha_required
    assert not login_client.captcha_solved

    image = await login_client.get_captcha_challenge()
    assert image == "data:image/png;base64,iVBORw0KGgo="

    with pytest.raises(auth.InvalidCaptcha):
        await login_client.request_mfa_verification("onewaysms", "WRONG")
    assert not login_client.captcha_solved

    await login_client.request_mfa_verification("onewaysms", "ABCD")
    assert not login_client.captcha_solved
    assert login_client.captcha_image == ""
    assert login_server["mfa_requested"] == "onewaysms"

    with pytest.raises(auth.InvalidVerificationCode):
        await login_client.verify_mfa_code("000000")
    with pytest.raises(auth.InvalidVerificationCode):
        await login_client.verify_mfa_code("000000")
    with pytest.raises(auth.MfaCallTimeout):
        await login_client.verify_mfa_code("000000")
    assert not login_server["exchanged"]

    await login_client.get_captcha_challenge()
    await login_client.request_mfa_verification("onewaysms", "ABCD")
    login_client.mfa_requested_at -= 200
    with pytest.raises(auth.MfaCallTimeout):
        await login_client.verify_mfa_code("000000")

    await login_client.get_captcha_challenge()
    await login_client.request_mfa_verification("onewaysms", "ABCD")
    tokens = await login_client.verify_mfa_code("123456")
    assert tokens["refresh_token"] == "test-refresh"
    assert login_server["exchanged"]


@pytest.mark.parametrize(
    ("phone_numbers", "masked_phone"),
    [
        (
            [None, {"MaskedNumber": "XXX-XXX-0000"}, {"Id": 2, "MaskedNumber": "XXX-XXX-4551"}],
            "XXX-XXX-4551",
        ),
        ([None, "XXX-XXX-4550", {"Id": None}], None),
    ],
)
async def test_phonefactor_ignores_phone_entries_without_an_id(
    login_server, login_client, phone_numbers, masked_phone
):
    login_server["failure"] = "phonefactor"
    login_server["phone_numbers"] = phone_numbers
    with pytest.raises(auth.LoginChallenge):
        await login_client.login("owner@example.test", "test-only-password")
    assert login_client.is_phonefactor_challenge is (masked_phone is not None)
    if masked_phone is not None:
        assert login_client.masked_phone == masked_phone


async def test_phonefactor_call_login_and_timeout(login_server, login_client):
    login_server["failure"] = "phonefactor"
    login_server["captcha_required"] = False
    with pytest.raises(auth.LoginChallenge):
        await login_client.login("owner@example.test", "test-only-password")
    assert login_client.is_phonefactor_challenge
    assert not login_client.captcha_required
    assert login_client.captcha_solved

    await login_client.request_mfa_verification("dialphone")
    assert login_server["mfa_requested"] == "dialphone"

    login_server["call_poll_statuses"] = ["449", "449"]
    with pytest.raises(auth.MfaCallTimeout):
        await login_client.poll_mfa_call()
    assert login_server["call_polls"] == 2
    assert not login_server["exchanged"]

    login_server["call_polls"] = 0
    login_server["call_poll_statuses"] = ["449", "200"]
    tokens = await login_client.poll_mfa_call()
    assert login_server["call_polls"] == 2
    assert tokens["refresh_token"] == "test-refresh"
    assert login_server["exchanged"]


CAPTCHA = "/policy/SelfAsserted/DisplayControlAction/vbeta/captchaControlChallengeCode"
VERIFY = "/policy/Phonefactor/verify"


def answer(login_server, path, body, status=200):
    """Have the sign-in server answer one path with a body of the test's own."""
    login_server.update(
        response_path=path,
        response_body=body if isinstance(body, str) else json.dumps(body),
        response_status=status,
    )


async def reach_phone_verification(login_server, login_client, *, captcha=True):
    login_server["failure"] = "phonefactor"
    login_server["captcha_required"] = captcha
    with pytest.raises(auth.LoginChallenge):
        await login_client.login("owner@example.test", "test-only-password")


@pytest.mark.parametrize("page", ["<html></html>", "SETTINGS = {broken", "SETTINGS = [1, 2];"])
def test_page_without_usable_settings_is_rejected(page):
    with pytest.raises(auth.LoginError, match="sign-in page has changed"):
        auth.page_variable(page, "SETTINGS")


def test_page_settings_are_read_from_the_script():
    page = '<script>var SETTINGS = {"api": "Phonefactor"}; var OTHER = 1;</script>'
    assert auth.page_variable(page, "SETTINGS") == {"api": "Phonefactor"}


async def test_unexpected_first_step_is_rejected(login_server, login_client):
    answer(login_server, "/authorize", 'SETTINGS = {"api": "SelfAsserted"};')
    with pytest.raises(auth.LoginError, match="unexpected sign-in step"):
        await login_client.login("owner@example.test", "test-only-password")
    assert not login_server["form_accepted"]


@pytest.mark.parametrize(
    ("body", "status"), [("Service unavailable", 503), ("<html></html>", 200), ("[]", 200)]
)
async def test_bad_form_answers_report_connection_failure(login_server, login_client, body, status):
    answer(login_server, "/policy/SelfAsserted", body, status)
    with pytest.raises(auth.LoginError) as error:
        await login_client.login("owner@example.test", "test-only-password")
    assert type(error.value) is auth.LoginError
    assert not login_server["exchanged"]


@pytest.mark.parametrize(
    ("body", "status", "message"),
    [
        ("", 302, "invalid sign-in redirect"),
        ("Service unavailable", 503, "returned HTTP 503"),
    ],
)
async def test_bad_sign_in_pages_are_rejected(login_server, login_client, body, status, message):
    answer(login_server, "/authorize", body, status)
    with pytest.raises(auth.LoginError, match=message):
        await login_client.login("owner@example.test", "test-only-password")


@pytest.mark.parametrize(
    ("body", "status", "exception", "message"),
    [
        ("Bad request", 400, auth.InvalidAuth, "authorization code"),
        ('{"access_token": "test-access"}', 200, auth.LoginError, "required login tokens"),
    ],
)
async def test_unusable_token_answers_are_rejected(
    login_server, login_client, body, status, exception, message
):
    answer(login_server, "/token", body, status)
    with pytest.raises(exception, match=message) as error:
        await login_client.login("owner@example.test", "test-only-password")
    assert type(error.value) is exception


async def test_phone_step_without_phone_numbers_is_not_a_phone_challenge(
    login_server, login_client
):
    settings = {
        "api": "Phonefactor",
        "hosts": {"tenant": "/policy", "policy": "test-policy"},
        "csrf": "mfa-csrf",
        "transId": "mfa-transaction",
    }
    answer(
        login_server,
        "/policy/api/CombinedSigninAndSignup/confirmed",
        f"SETTINGS = {json.dumps(settings)};",
    )
    with pytest.raises(auth.LoginChallenge):
        await login_client.login("owner@example.test", "test-only-password")
    assert login_client.phone_numbers == []
    assert not login_client.is_phonefactor_challenge
    assert login_client.masked_phone == "your phone"
    assert not login_client.captcha_required


@pytest.mark.parametrize(
    "challenge",
    [
        {"status": "500"},
        {"status": "200"},
        {"status": "200", "challengeId": 7, "challengeString": "iVBORw0KGgo="},
        {"status": "200", "challengeId": "challenge-1", "challengeString": "text/html,AAAA"},
        {
            "status": "200",
            "challengeId": "challenge-1",
            "challengeString": "data:image/png;base64,not base64!",
        },
        # The image goes into the form's Markdown, which this would add a remote image to.
        {
            "status": "200",
            "challengeId": "challenge-1",
            "challengeString": "data:image/png)![x](https://example.invalid/x.png),AAAA",
        },
    ],
)
async def test_unusable_captcha_challenge_is_rejected(login_server, login_client, challenge):
    await reach_phone_verification(login_server, login_client)
    answer(login_server, CAPTCHA + "/GetChallenge", challenge)
    with pytest.raises(auth.LoginError) as error:
        await login_client.get_captcha_challenge()
    assert type(error.value) is auth.LoginError
    assert login_client.captcha_image == ""
    assert login_client.captcha_challenge_id == ""


async def test_captcha_image_without_a_header_is_a_png(login_server, login_client):
    await reach_phone_verification(login_server, login_client)
    answer(
        login_server,
        CAPTCHA + "/GetChallenge",
        {"status": "200", "challengeId": "challenge-1", "challengeString": "iVBORw0KGgo="},
    )
    assert await login_client.get_captcha_challenge() == "data:image/png;base64,iVBORw0KGgo="


async def test_captcha_answers(login_server, login_client):
    await reach_phone_verification(login_server, login_client)
    await login_client.get_captcha_challenge()
    with pytest.raises(auth.InvalidCaptcha, match="Enter the characters"):
        await login_client.verify_captcha("   ")

    answer(login_server, CAPTCHA + "/VerifyChallenge", {"status": "400"})
    with pytest.raises(auth.InvalidCaptcha, match="did not accept"):
        await login_client.verify_captcha("ABCD")
    answer(login_server, CAPTCHA + "/VerifyChallenge", {"status": "500", "reason": "Broken"})
    with pytest.raises(auth.LoginError, match="could not verify") as error:
        await login_client.verify_captcha("ABCD")
    assert type(error.value) is auth.LoginError
    assert not login_client.captcha_solved

    # The sign-in service can waive the challenge.
    answer(
        login_server,
        CAPTCHA + "/VerifyChallenge",
        {"status": "200", "reason": "UserMessageIfBypass"},
    )
    await login_client.verify_captcha("ABCD")
    assert login_client.captcha_solved
    # Once solved, it isn't sent again.
    answer(login_server, CAPTCHA + "/VerifyChallenge", {"status": "500"})
    await login_client.verify_captcha("ABCD")


@pytest.mark.parametrize(
    ("status", "exception", "message"),
    [
        ("429", auth.LoginRateLimited, "limited sign-in requests"),
        ("448", auth.LoginError, "unreachable"),
        ("500", auth.LoginError, "could not start phone verification"),
    ],
)
async def test_phone_verification_that_cannot_start(
    login_server, login_client, status, exception, message
):
    await reach_phone_verification(login_server, login_client, captcha=False)
    login_server["verify_request_status"] = status
    with pytest.raises(exception, match=message) as error:
        await login_client.request_mfa_verification("onewaysms")
    assert type(error.value) is exception
    assert login_client.mfa_requested_at is None


@pytest.mark.parametrize(
    ("body", "status"), [("Too many requests", 429), ('{"status": "429"}', 200)]
)
async def test_a_rate_limited_captcha_says_to_wait(login_server, login_client, body, status):
    await reach_phone_verification(login_server, login_client)
    answer(login_server, CAPTCHA + "/GetChallenge", body, status)
    with pytest.raises(auth.LoginRateLimited):
        await login_client.get_captcha_challenge()
    assert login_client.captcha_image == ""


async def test_a_rate_limited_call_poll_says_to_wait(login_server, login_client):
    await reach_phone_verification(login_server, login_client, captcha=False)
    await login_client.request_mfa_verification("dialphone")
    login_server["call_poll_statuses"] = ["449", "429"]
    with pytest.raises(auth.LoginRateLimited):
        await login_client.poll_mfa_call()


@pytest.mark.parametrize(
    ("status", "exception"), [("429", auth.LoginRateLimited), ("500", auth.LoginError)]
)
async def test_code_check_that_fails(login_server, login_client, status, exception):
    await reach_phone_verification(login_server, login_client, captcha=False)
    await login_client.request_mfa_verification("onewaysms")
    with pytest.raises(auth.InvalidVerificationCode, match="Enter the 6-digit"):
        await login_client.verify_mfa_code("  ")
    answer(login_server, VERIFY, {"status": status})
    with pytest.raises(exception) as error:
        await login_client.verify_mfa_code("123456")
    assert type(error.value) is exception
    assert not login_server["exchanged"]


@pytest.mark.parametrize(
    ("status", "exception", "message"),
    [
        ("448", auth.MfaCallTimeout, "unreachable"),
        ("500", auth.LoginError, "could not complete phone call"),
    ],
)
async def test_phone_call_that_fails(login_server, login_client, status, exception, message):
    await reach_phone_verification(login_server, login_client, captcha=False)
    await login_client.request_mfa_verification("dialphone")
    login_server["call_poll_statuses"] = [status]
    with pytest.raises(exception, match=message) as error:
        await login_client.poll_mfa_call()
    assert type(error.value) is exception
    assert login_server["call_polls"] == 1


async def test_code_expiry_without_usable_limits_from_the_page(login_client, monkeypatch):
    """A page that gives no usable limits gets three tries and 100 seconds."""
    login_client.settings = {"config": {"retryLimit": "many", "pollIntervalInMilliseconds": "soon"}}
    # Nothing was requested yet, so nothing can have expired.
    assert not login_client._mfa_verification_expired()
    login_client.mfa_attempts = 3
    assert login_client._mfa_verification_expired()

    login_client.mfa_attempts = 0
    monkeypatch.setattr(auth.time, "monotonic", lambda: 1000.0)
    login_client.mfa_requested_at = 901.0
    assert not login_client._mfa_verification_expired()
    login_client.mfa_requested_at = 900.0
    assert login_client._mfa_verification_expired()


@pytest.mark.parametrize(
    ("config", "polling"),
    [
        (["not", "a", "mapping"], (5.0, 20)),
        ("text", (5.0, 20)),
        ({"pollIntervalInMilliseconds": float("inf")}, (5.0, 20)),
        ({"pollIntervalInMilliseconds": 10**9, "pollLimit": 99}, (30.0, 20)),
        ({"pollIntervalInMilliseconds": "0", "pollLimit": "2"}, (0.0, 2)),
    ],
)
async def test_call_polling_settings_from_the_page(login_client, config, polling):
    """Settings the page gets wrong use its defaults, and a poll never waits long."""
    login_client.settings = {"config": config}
    assert login_client._call_polling() == polling
    assert not login_client._mfa_verification_expired()
