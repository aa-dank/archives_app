"""CAAN lookup feedback, direct-link recovery, and projectless detail pages."""

from html.parser import HTMLParser
from urllib.parse import quote, urlsplit

import pytest

from archives_application import create_app, db
from archives_application.models import CAANModel, ProjectCaanModel, ProjectModel


class TestConfig:
    TESTING = True
    SECRET_KEY = "caan-lookup-test"
    SQLALCHEMY_DATABASE_URI = "sqlite://"
    SQLALCHEMY_TRACK_MODIFICATIONS = False
    GOOGLE_CLIENT_ID = "caan-lookup-test-client"
    KEY_VALUE_STORE_URL = "redis://localhost:6379/0"
    WTF_CSRF_ENABLED = False
    USER_ARCHIVES_LOCATION = r"Z:\Archives"
    GOOGLE_MAPS_EMBED_API_KEY = "test-map-key"


@pytest.fixture()
def app():
    app = create_app(TestConfig)
    with app.app_context():
        db.engine.raw_connection().create_function(
            "btrim", 1, lambda value: value.strip() if value else value,
            deterministic=True,
        )
        tables = [CAANModel.__table__, ProjectModel.__table__, ProjectCaanModel.__table__]
        for table in tables:
            table.create(db.engine)
        db.session.add_all([
            CAANModel(
                id=1, caan="7110", name="Library", description="Campus library",
                address_street="100 Campus Drive", address_city="Santa Cruz",
                address_zip="95064", area="Main campus", latitude=37, longitude=-122,
            ),
            CAANModel(id=2, caan="70A", name="Annex"),
        ])
        db.session.commit()
        yield app
        db.session.remove()
        for table in reversed(tables):
            table.drop(db.engine)


@pytest.fixture()
def client(app):
    return app.test_client()


class Inputs(HTMLParser):
    def __init__(self, html):
        super().__init__()
        self.fields = {}
        self.feed(html)

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        if tag == "input" and "name" in attrs:
            self.fields[attrs["name"]] = attrs


@pytest.mark.parametrize("method", ["GET", "POST"])
@pytest.mark.parametrize("value", ["not-a-caan", "9999", '<script>alert("x")</script>'])
def test_missing_search_stays_on_form_with_values_and_accessible_error(client, method, value):
    values = {"enter_caan": value, "search_query": "library"}
    response = client.open(
        "/caan_search", method=method,
        **({"query_string": values} if method == "GET" else {"data": values}),
    )
    assert response.status_code == 200
    assert "Location" not in response.headers
    assert "No CAAN found for" in response.text
    assert "clear this field and use Search Query" in response.text
    assert '<script>alert("x")</script>' not in response.text
    fields = Inputs(response.text).fields
    assert fields["enter_caan"]["value"] == value
    assert fields["search_query"]["value"] == "library"
    assert "is-invalid" in fields["enter_caan"]["class"]
    assert fields["enter_caan"]["aria-invalid"] == "true"
    assert fields["enter_caan"]["aria-describedby"] == "enter-caan-errors"


@pytest.mark.parametrize("method", ["GET", "POST"])
@pytest.mark.parametrize("value", [" 7110 ", "70A"])
def test_existing_exact_search_redirects_with_trimmed_value(client, method, value):
    values = {"enter_caan": value, "search_query": "ignored"}
    response = client.open(
        "/caan_search", method=method,
        **({"query_string": values} if method == "GET" else {"data": values}),
    )
    assert response.status_code == 302
    assert urlsplit(response.location).path == f"/caan_info/{value.strip()}"
    detail = client.get(response.location)
    assert detail.status_code == 200
    assert "No associated projects found" in detail.text


@pytest.mark.parametrize("value", ["missing", '<img src=x onerror="alert(1)">'])
def test_missing_direct_link_renders_styled_404_with_editable_search(client, value):
    response = client.get(f"/caan_info/{quote(value, safe='')}")
    assert response.status_code == 404
    assert "<h2>CAAN not found</h2>" in response.text
    assert 'class="alert alert-warning"' in response.text
    assert 'href="/caan_search">Back to CAAN Search</a>' in response.text
    assert 'method="GET" action="/caan_search"' in response.text
    assert Inputs(response.text).fields["enter_caan"]["value"] == value
    assert '<img src=x onerror="alert(1)">' not in response.text


def test_projectless_caan_shows_metadata_and_map(client):
    response = client.get("/caan_info/7110")
    assert response.status_code == 200
    for text in (
        "CAAN 7110: Library", "Campus library", "100 Campus Drive",
        "Santa Cruz", "95064", "Main campus", "No associated projects found",
        'title="Map showing the approximate center of CAAN 7110"',
    ):
        assert text in response.text
    assert "Associated Projects:" not in response.text


def test_caan_project_table_preserves_sorting_links_and_escaped_content(app, client):
    with app.app_context():
        db.session.add_all([
            ProjectModel(id=1, number="6300-11", name="Later", drawings=True),
            ProjectModel(id=2, number="6300-7A", name="<b>Earlier</b>", drawings=True,
                         file_server_location="6300-7A/Library"),
            ProjectModel(id=3, number="1000", name="Unknown drawings", drawings=None),
            ProjectModel(id=4, number="0001", name="No drawings", drawings=False),
        ])
        db.session.add_all([
            ProjectCaanModel(project_id=project_id, caan_id=1)
            for project_id in range(1, 5)
        ])
        db.session.commit()
    response = client.get("/caan_info/7110")
    assert response.status_code == 200
    assert "No associated projects found" not in response.text
    assert response.text.index(">6300-7A</a>") < response.text.index(">6300-11</a>")
    assert response.text.index(">6300-11</a>") < response.text.index(">1000</a>")
    assert response.text.index(">1000</a>") < response.text.index(">0001</a>")
    assert 'href="/project_info?project_id=2"' in response.text
    assert "View summary</a>" in response.text
    assert r"Z:\Archives\6300-7A\Library" in response.text
    assert "Not recorded in database" in response.text
    assert "&lt;b&gt;Earlier&lt;/b&gt;" in response.text
    assert "<b>Earlier</b>" not in response.text


def test_get_lookup_feedback_works_with_csrf_enabled(app, client):
    app.config["WTF_CSRF_ENABLED"] = True
    assert client.get("/caan_search?enter_caan=missing").status_code == 200
    assert client.get("/caan_search?enter_caan=7110").status_code == 302
    response = client.get("/caan_info/missing")
    assert response.status_code == 404
    assert 'name="csrf_token"' not in response.text


@pytest.fixture()
def alias_caans(app):
    with app.app_context():
        db.session.add_all([
            CAANModel(
                id=3, caan="7179", name="Nat Sci 2 Main Building",
                description="Teaching laboratories",
                aliases="Natural Sciences 2\nNS2\nScience Hill",
            ),
            CAANModel(id=4, caan="7180", aliases="Natural Sciences Annex"),
        ])
        db.session.commit()


@pytest.mark.parametrize("query, expected", [
    ("nAtUrAl ScIeNcEs", ["7179", "7180"]),
    ("NS2", ["7179"]),
    ("Scien", ["7179", "7180"]),
    ("7179 natural sciences", ["7179"]),
    ("Main natural laboratories", ["7179"]),
    ("NS2 Hill", ["7179"]),
    ("natural sciences annex", ["7180"]),
    ("natural missing", []),
])
def test_alias_search_preserves_substring_and_cross_field_and_matching(
    app, client, alias_caans, query, expected,
):
    response = client.get("/caan_search", query_string={"search_query": query})
    assert response.status_code == 200
    for caan in ("7110", "70A", "7179", "7180"):
        assert (f'href="/caan_info/{caan}"' in response.text) == (caan in expected)
    if expected:
        assert response.text.count('href="/caan_info/') == len(expected)
        positions = [response.text.index(f'href="/caan_info/{caan}"') for caan in expected]
        assert positions == sorted(positions)
    else:
        assert "No results." in response.text


@pytest.mark.parametrize("aliases", [None, "", " \n\t"])
def test_empty_aliases_preserve_existing_search_and_detail(app, client, aliases):
    with app.app_context():
        db.session.get(CAANModel, 1).aliases = aliases
        db.session.commit()
    for url in ("/caan_search?search_query=library", "/caan_info/7110"):
        response = client.get(url)
        assert response.status_code == 200
        assert "Library" in response.text
        assert "Also known as:" not in response.text


def test_alias_display_formats_lines_and_escapes_html(app, client):
    with app.app_context():
        db.session.get(CAANModel, 1).aliases = (
            '  Campus Library \r\n\r\n <script>alert("alias")</script> \n'
        )
        db.session.commit()
    for url in ("/caan_search?search_query=campus", "/caan_info/7110"):
        response = client.get(url)
        assert response.status_code == 200
        assert "Also known as:" in response.text
        assert 'Campus Library; &lt;script&gt;alert(&#34;alias&#34;)&lt;/script&gt;' in response.text
        assert '<script>alert("alias")</script>' not in response.text


def test_alias_updates_are_visible_on_the_next_search(app, client):
    url = "/caan_search?search_query=McHenry"
    assert "No results." in client.get(url).text
    with app.app_context():
        db.session.get(CAANModel, 1).aliases = "McHenry"
        db.session.commit()
    response = client.get(url)
    assert response.status_code == 200
    assert 'href="/caan_info/7110"' in response.text
    assert "Also known as:" in response.text


def test_aliases_use_general_search_and_keep_exact_caan_navigation(client, alias_caans):
    response = client.get("/caan_search?enter_caan=NS2")
    assert response.status_code == 200
    assert "No CAAN found for" in response.text
    assert "search by name, description, or aliases" in response.text
    response = client.get("/caan_search?enter_caan=7179")
    assert response.status_code == 302
    assert urlsplit(response.location).path == "/caan_info/7179"
