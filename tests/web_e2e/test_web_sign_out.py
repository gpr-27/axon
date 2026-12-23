"""Sign out everywhere, from the command palette: the browser that asks goes on, everybody else is out."""
from app import BOX, new_chat, send

FEED = "document.querySelector('.pane.on .feed')"


def test_sign_out_everywhere_keeps_this_browser(app, browser):
    sid, p = new_chat(app, browser)
    elsewhere = app.cookie                              # the same sign-in, as another browser would hold it
    p.key("k", ctrl=True)
    p.wait("!!document.querySelector('.palette input')")
    p.type("sign out")
    p.wait("[...document.querySelectorAll('.palette .it')].some(i => i.innerText.includes('Sign out everywhere'))")
    p.key("Enter")
    p.wait("document.body.innerText.includes('Every other browser and all phones are signed out.')")
    assert app.http("GET", "/api/info", cookie=elsewhere)[0] == 401
    p.pause(2.5)                                        # its own stream was cut too, and comes back by itself
    p.wait(f"!!{BOX}")
    send(p, "still here")
    p.wait(f"{FEED}.innerText.includes('OK, noted.')")
    p.close()
