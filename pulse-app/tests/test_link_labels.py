from bs4 import BeautifulSoup

from audits.geo_aeo.engine import _accessible_link_label


def test_link_name_capture_uses_text_accessible_label_or_image_alt():
    soup = BeautifulSoup(
        '<a href="/text"><span>About</span> us</a>'
        '<a href="/aria" aria-label="Contact support"></a>'
        '<a href="/image"><img src="/logo.png" alt="Company home"></a>'
        '<a href="/blank"><svg aria-hidden="true"></svg></a>',
        "html.parser",
    )
    assert [_accessible_link_label(anchor) for anchor in soup.find_all("a")] == [
        "About us", "Contact support", "Company home", "",
    ]
