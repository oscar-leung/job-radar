from job_radar.inbox import fetch


class FakeIMAP:
    def __init__(self):
        self.literal = None
        self.calls = []

    def search(self, charset, *criteria):
        self.calls.append((charset, criteria, self.literal))
        return "OK", [b""]


def test_fetch_sends_query_with_quotes_as_literal():
    m = FakeIMAP()
    assert fetch(m, '"Acme, Inc." newer_than:60d') == []
    charset, criteria, literal = m.calls[0]
    assert charset == "UTF-8"
    assert criteria == ("X-GM-RAW",)
    assert literal == b'"Acme, Inc." newer_than:60d'
