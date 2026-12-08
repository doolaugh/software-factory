"""What the desktop app hands to the person's browser, and that its window stays on its own UI: Api.open_url's
accepted and refused URLs, and keep_on_ui, which puts the UI back when the window has loaded any other page."""

import importlib
import sys
import types

import pytest


@pytest.fixture
def app(tmp_path, monkeypatch):
    """desktop/app.py with its files in a temporary folder. It needs pywebview only to open a window, so
    where that is not installed an empty module stands in for it while the test runs."""
    try:
        importlib.import_module("webview")
        stood_in = False
    except ImportError:
        stood_in = True
        monkeypatch.setitem(sys.modules, "webview", types.ModuleType("webview"))
    app = importlib.import_module("desktop.app")
    monkeypatch.setattr(app, "CONFIG_FILE", tmp_path / "config.json")
    monkeypatch.setattr(app.Api, "_setup_resume", lambda self: None)
    monkeypatch.setattr(app.Api, "_assistant_expire_history", lambda self: 0)
    yield app
    if stood_in:                                                        # no later import finds one built on the stand-in
        sys.modules.pop("desktop.app", None)
        vars(sys.modules["desktop"]).pop("app", None)


@pytest.fixture
def opened(app, monkeypatch):
    """Every URL the app gave the browser."""
    urls = []
    monkeypatch.setattr(app.webbrowser, "open", lambda url, *args, **kwargs: urls.append(url))
    return urls


@pytest.mark.parametrize("url", [
    "https://github.com/acme/demo/pull/12",
    "https://example.com/spec?page=2#rules",
    "http://localhost:8000/",
    "http://127.0.0.1:8765/x",
    "http://localhost",
    "http://localhost/",
    "http://127.0.0.1:5173/login?next=/cart#top",
    "http://localhost:3000?tab=2",
])
def test_open_url_opens_web_pages_and_pages_served_from_this_mac(app, opened, url):
    assert app.Api().open_url(url) is None
    assert opened == [url]


@pytest.mark.parametrize("url", [
    "file:///etc/passwd",
    "javascript:alert(1)",
    "http://example.com/",                      # plain http is for this Mac's own pages only
    "http://localhost.example.com/",            # a host that only starts like this Mac's
    "http://127.0.0.1.example.com/",
    "http://localhost@example.com/",            # this Mac's name as the user of another host
    "http://localhost:8000@example.com/",
    "http://localhost:port/",
    "http://127.0.0.10/",
    "http://localhost:8000/ --flag",
    " http://localhost:8000/",
    "http://localhost:8000/\n",
    "HTTP://LOCALHOST:8000/",
    "ftp://localhost/file",
    "data:text/html,<p>hi</p>",
    "about:blank",
    "localhost:8000",
    "//localhost:8000/",
    "",
    None,
    8000,
])
def test_open_url_refuses_everything_else(app, opened, url):
    assert app.Api().open_url(url) is None
    assert opened == []


# ---- the window stays on the UI ------------------------------------------------------------------------------------

UI_URL = "http://127.0.0.1:42001/index.html"


class Window:
    """pywebview's window, as much of it as keep_on_ui uses: the `loaded` event, to which a handler is added with
    `+=`, the URL of the page that is showing, and load_url. `goes_to` is the window loading a page, however it
    came to: it shows the page and then tells the handlers, as pywebview does once a page has loaded."""

    class Loaded:
        def __init__(self):
            self.handlers = []

        def __iadd__(self, handler):
            self.handlers.append(handler)
            return self

    def __init__(self):
        self.events = types.SimpleNamespace(loaded=self.Loaded())
        self.url, self.loads = None, []

    def get_current_url(self):
        return self.url

    def load_url(self, url):
        self.loads.append(url)
        self.goes_to(url)

    def goes_to(self, url):
        self.url = url
        for handler in self.events.loaded.handlers:
            handler()


@pytest.fixture
def window(app, opened):
    """The app's window with the UI loaded in it, kept on the UI as main() keeps it."""
    window = Window()
    app.keep_on_ui(window, app.Api().open_url)
    window.goes_to(UI_URL)
    assert (window.url, window.loads, opened) == (UI_URL, [], [])
    return window


@pytest.mark.parametrize("url", ["https://github.com/acme/demo/pull/12", "http://localhost:8000/"])
def test_a_window_that_went_to_another_page_is_put_back_on_the_ui_and_the_page_opens_in_the_browser(window, opened, url):
    window.goes_to(url)
    assert (window.url, window.loads, opened) == (UI_URL, [UI_URL], [url])
    window.goes_to(url)                                     # and every time, not once
    assert (window.url, window.loads, opened) == (UI_URL, [UI_URL, UI_URL], [url, url])


@pytest.mark.parametrize("url", ["file:///etc/passwd", "http://example.com/"])
def test_a_page_the_app_does_not_open_is_left_as_well_and_not_handed_to_the_browser(window, opened, url):
    window.goes_to(url)
    assert (window.url, window.loads, opened) == (UI_URL, [UI_URL], [])


@pytest.mark.parametrize("url", ["http://127.0.0.1:42001/other.html", "http://127.0.0.1:42002/index.html",
                                 "https://127.0.0.1:42001/index.html", "http://localhost:42001/index.html"])
def test_only_the_page_the_window_started_on_is_the_ui(window, opened, url):
    window.goes_to(url)                                     # another page, port, scheme or name of this Mac
    assert (window.url, window.loads, opened) == (UI_URL, [UI_URL], [url])


@pytest.mark.parametrize("url", [UI_URL, UI_URL + "#board", UI_URL + "?project=demo", "HTTP://127.0.0.1:42001/index.html"])
def test_the_ui_itself_is_left_alone_when_it_loads_again(window, opened, url):
    window.goes_to(url)
    assert (window.url, window.loads, opened) == (url, [], [])


def test_a_window_with_no_page_yet_is_not_taken_for_the_ui(app, opened):
    window = Window()
    app.keep_on_ui(window, app.Api().open_url)
    window.goes_to(None)                                    # pywebview's answer while the window shows about:blank
    window.goes_to(UI_URL)
    window.goes_to("https://example.com/")
    assert (window.url, window.loads, opened) == (UI_URL, [UI_URL], ["https://example.com/"])
