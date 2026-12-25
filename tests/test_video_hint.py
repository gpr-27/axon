from axon.features.browser_bridge import _video_hint

TAB = "Talk - YouTube | https://www.youtube.com/watch?v=x"


def test_a_time_on_a_video_page_names_the_call():
    assert "action='video' and text='37:40'" in _video_hint("go at 37:40 time stamp", TAB)
    assert "text='1:02:03'" in _video_hint("play from 1:02:03", TAB)


def test_no_hint_without_a_time_or_a_video_site():
    assert _video_hint("summarise this", TAB) == ""
    assert _video_hint("book the 10:30 slot", "Calendar | https://example.com/") == ""
