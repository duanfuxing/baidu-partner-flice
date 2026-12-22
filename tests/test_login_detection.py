"""登录检测提速：本地 HTML + 无头 Chrome 夹具，不连接百度服务器。"""

import time
from unittest.mock import Mock

import pytest
from playwright.sync_api import sync_playwright

from src import browser as browser_module
from src.browser import WORKBENCH_URL, BrowserConfig, BrowserSession
from src.errors import AuthenticationRequired

LOGIN_URL = "https://cas.baidu.com/?tpl=partner"
BUSY_WORKBENCH = """<html><body><div>工作台</div><div>客户管理</div>
<script>setInterval(() => fetch('/poll').catch(() => {}), 100);</script></body></html>"""
LOGIN_PAGE = "<html><body><div>扫码登录</div><div>账号登录</div></body></html>"


@pytest.fixture(scope="module")
def chrome():
    with sync_playwright() as p:
        instance = p.chromium.launch(channel="chrome", headless=True)
        yield instance
        instance.close()


@pytest.fixture
def make_session(chrome):
    contexts = []

    def factory(routes, *, cookie=True, timeout_ms=8_000):
        context = chrome.new_context()
        contexts.append(context)
        if cookie:
            context.add_cookies(
                [{"name": "__cas__st__289", "value": "test", "url": "https://partner.baidu.com"}]
            )
        context.route("**/*", routes)
        session = BrowserSession(BrowserConfig(timeout_ms=timeout_ms))
        session.context = context
        return session

    yield factory
    for context in contexts:
        context.close()


def _html(route, body):
    route.fulfill(body=body, content_type="text/html; charset=utf-8")


def _redirect(route, target):
    # 不用 HTTP 302：route.fulfill 的重定向目标不会再被拦截，会访问真实服务器。
    _html(route, f"<html><body><script>location.replace('{target}')</script></body></html>")


def _open(session):
    page = session.new_page()
    page.goto(WORKBENCH_URL, wait_until="domcontentloaded")
    return page


def test_busy_workbench_detected_without_networkidle(make_session):
    def routes(route):
        if route.request.url.endswith("/poll"):
            route.fulfill(body="{}", content_type="application/json")
        else:
            _html(route, BUSY_WORKBENCH)

    session = make_session(routes)
    started = time.monotonic()
    page = _open(session)
    result = session._detect_login_state(page)
    assert result is page
    assert time.monotonic() - started < 3


def test_login_page_detected_after_confirm_window(make_session):
    def routes(route):
        if route.request.url.startswith(WORKBENCH_URL):
            _redirect(route, LOGIN_URL)
        else:
            _html(route, LOGIN_PAGE)

    session = make_session(routes)
    page = _open(session)
    started = time.monotonic()
    assert session._detect_login_state(page) is None
    elapsed = time.monotonic() - started
    assert 1.4 <= elapsed < 4


def test_transient_login_page_then_workbench_is_logged_in(make_session):
    transient = """<html><body><div>账号登录</div>
<script>setTimeout(() => location.href = 'https://partner.baidu.com/portal/workbench?ok=1', 500);</script>
</body></html>"""

    def routes(route):
        url = route.request.url
        if url.startswith(WORKBENCH_URL + "?ok=1"):
            _html(route, BUSY_WORKBENCH)
        elif url.endswith("/poll"):
            route.fulfill(body="{}")
        elif url.startswith(WORKBENCH_URL):
            _redirect(route, LOGIN_URL)
        else:
            _html(route, transient)

    session = make_session(routes)
    page = _open(session)
    result = session._detect_login_state(page)
    assert result is page
    assert "ok=1" in page.url


TRANSIT_URL = "https://transit.baidu.com/hold"


def test_undetermined_page_reopens_workbench_once(make_session, monkeypatch):
    monkeypatch.setattr(browser_module, "REFRESH_AFTER_SECONDS", 0.5)
    served = []

    def routes(route):
        url = route.request.url
        if url.endswith("/poll"):
            route.fulfill(body="{}")
        elif url.startswith(WORKBENCH_URL):
            served.append(url)
            if len(served) == 1:
                _redirect(route, TRANSIT_URL)
            else:
                _html(route, BUSY_WORKBENCH)
        else:
            _html(route, "<html><body></body></html>")

    session = make_session(routes)
    page = _open(session)
    assert session._detect_login_state(page) is page
    assert len(served) == 2


def test_undetermined_page_reopens_only_once_then_times_out(make_session, monkeypatch):
    monkeypatch.setattr(browser_module, "REFRESH_AFTER_SECONDS", 0.3)
    served = []

    def routes(route):
        url = route.request.url
        if url.startswith(WORKBENCH_URL):
            served.append(url)
            _redirect(route, TRANSIT_URL)
        else:
            _html(route, "<html><body></body></html>")

    session = make_session(routes, timeout_ms=1_500)
    page = _open(session)
    assert session._detect_login_state(page) is None
    assert len(served) == 2


def test_workbench_url_without_markers_needs_stable_window(make_session):
    session = make_session(lambda route: _html(route, "<html><body>加载中</body></html>"))
    page = _open(session)
    started = time.monotonic()
    assert session._detect_login_state(page) is page
    assert 2.9 <= time.monotonic() - started < 5


def test_workbench_client_redirect_to_login_is_not_logged_in(make_session):
    loading = f"""<html><body>加载中
<script>setTimeout(() => location.href = '{LOGIN_URL}', 1000);</script></body></html>"""

    def routes(route):
        if route.request.url.startswith(WORKBENCH_URL):
            _html(route, loading)
        else:
            _html(route, LOGIN_PAGE)

    session = make_session(routes)
    page = _open(session)
    assert session._detect_login_state(page) is None


def test_cookie_detection_uses_name_prefix_and_requires_value(make_session):
    session = make_session(lambda route: _html(route, ""), cookie=False)
    assert session._has_login_cookie() is False
    session.context.add_cookies(
        [{"name": "__cas__st__289", "value": "", "url": "https://partner.baidu.com"}]
    )
    assert session._has_login_cookie() is False
    session.context.add_cookies(
        [{"name": "__cas__st__289", "value": "v", "url": "https://partner.baidu.com"}]
    )
    assert session._has_login_cookie() is True


def test_cookie_read_failure_is_undetermined():
    session = BrowserSession()
    assert session._has_login_cookie() is None
    session.context = Mock()
    session.context.cookies.side_effect = RuntimeError("closed")
    assert session._has_login_cookie() is None


def test_missing_cookie_skips_page_detection_and_requires_manual_login():
    session = BrowserSession()
    page = Mock()
    verified = Mock()
    session.new_page = Mock(return_value=page)
    session._has_login_cookie = Mock(return_value=False)
    session._detect_login_state = Mock()
    session._wait_for_logged_in_page = Mock(return_value=verified)
    session._save_storage_state = Mock()
    prompts = []

    result = session.ensure_logged_in(prompt=lambda message: prompts.append(message) or "")

    session._detect_login_state.assert_not_called()
    page.goto.assert_called_once()
    assert prompts and result is verified
    session._save_storage_state.assert_called_once_with()


def test_missing_cookie_still_rejects_unverified_manual_login():
    session = BrowserSession()
    session.new_page = Mock(return_value=Mock())
    session._has_login_cookie = Mock(return_value=False)
    session._wait_for_logged_in_page = Mock(return_value=None)
    session._save_storage_state = Mock()

    with pytest.raises(AuthenticationRequired):
        session.ensure_logged_in(prompt=lambda _message: "")
    session._save_storage_state.assert_not_called()


def test_logged_in_detection_skips_manual_prompt():
    session = BrowserSession()
    page = Mock()
    session.new_page = Mock(return_value=page)
    session._has_login_cookie = Mock(return_value=True)
    session._detect_login_state = Mock(return_value=page)
    session._save_storage_state = Mock()
    prompt = Mock()

    assert session.ensure_logged_in(prompt=prompt) is page
    prompt.assert_not_called()
    session._save_storage_state.assert_called_once_with()


def test_partner_url_with_cas_in_query_is_not_login_host():
    page = Mock()
    page.url = "https://partner.baidu.com/portal/workbench?from=cas.baidu.com"
    assert BrowserSession._is_login_page(page) is False
    page.url = "https://cas.baidu.com/?tpl=partner"
    assert BrowserSession._is_login_page(page) is True
