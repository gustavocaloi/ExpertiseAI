import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app import kb_routes, services
from app.document_diff import compare_text
from app.security import TokenData, require_company_access, require_content_module
from test_document_search import isolated_store


def test_insert_delete_change_and_identity():
    assert compare_text("A", "A\n\nB")["counts"] == {"added": 1, "removed": 0, "changed": 0}
    assert compare_text("A\n\nB", "A")["counts"]["removed"] == 1
    result = compare_text("Prazo de 10 dias.", "Prazo de 15 dias.")
    assert result["counts"]["changed"] == 1
    assert [p["text"] for p in result["rows"][0]["old"] if p["changed"]] == ["10"]
    assert [p["text"] for p in result["rows"][0]["new"] if p["changed"]] == ["15"]
    assert compare_text("A\r\nB", "A B")["counts"]["removed"] == 1


def test_large_and_identical():
    text = "\n\n".join(f"Parágrafo {i}" for i in range(5000))
    assert not any(compare_text(text, text)["counts"].values())
    result = compare_text(text, text.replace("Parágrafo 2500", "Alteração 2500"))
    assert result["counts"]["changed"] == 1


@pytest.fixture()
def client(isolated_store, monkeypatch):
    app = FastAPI()
    app.include_router(kb_routes.router, prefix="/api/v1")
    user = TokenData(sub="test", user_id=1, company_id=1, role="editor", email="test@example.com")
    app.dependency_overrides[require_content_module] = lambda: user
    app.dependency_overrides[require_company_access] = lambda: user
    monkeypatch.setattr(kb_routes, "ACCESS_CONTROL_ENABLED", True)
    monkeypatch.setattr(kb_routes, "_allowed_areas_for_user", lambda company, user: {"geral"})
    return TestClient(app)


def create_versions():
    for i in range(1, 4):
        services.create_or_update_text_document(
            company_id=1, area="geral", categoria="ops", slug="teste",
            document_uuid=None, title="Teste", content=f"Prazo de {i * 10} dias.",
            author_email="editor@example.com", is_published=True,
        )


def test_real_history_and_nonconsecutive(client):
    create_versions()
    url = "/api/v1/empresas/1/documentos/geral/ops/teste/comparacao"
    response = client.get(url, params={"origem": "1", "destino": "3"})
    assert response.status_code == 200, response.text
    data = response.json()
    assert data["origem"]["version_uuid"] != data["destino"]["version_uuid"]
    assert data["counts"]["changed"] == 1
    assert client.get(url, params={"origem": "1", "destino": "1"}).json()["extent"] == 0
    assert client.get(url, params={"origem": "1", "destino": "99"}).status_code == 404
    assert client.get(url, params={"origem": "../1", "destino": "1"}).status_code == 400


def test_access_and_document_isolation(client):
    create_versions()
    params = {"origem": "1", "destino": "2"}
    base = "/api/v1/empresas"
    assert client.get(base + "/2/documentos/geral/ops/teste/comparacao", params=params).status_code == 403
    assert client.get(base + "/1/documentos/restrita/ops/teste/comparacao", params=params).status_code == 403
    assert client.get(base + "/1/documentos/geral/ops/outro/comparacao", params=params).status_code == 404


def test_empty_extraction(client, monkeypatch):
    create_versions()
    original = services.read_published_document_content
    def read(*args, **kwargs):
        data = original(*args, **kwargs)
        if args[-1] == "2":
            data["content"] = "  "
        return data
    monkeypatch.setattr(services, "read_published_document_content", read)
    response = client.get("/api/v1/empresas/1/documentos/geral/ops/teste/comparacao", params={"origem": "1", "destino": "2"})
    assert response.status_code == 422


def test_responsive_diff_controls_and_layout():
    from pathlib import Path
    css = Path("app/static/styles.css").read_text(encoding="utf-8")
    html = Path("app/static/index.html").read_text(encoding="utf-8")
    responsive = css.split("/* Document version comparison */", 1)[1]
    mobile = responsive.split("@media (max-width: 640px)", 1)[1]
    assert ".diff-split { grid-template-columns: minmax(0, 1fr); }" in mobile
    assert ".diff-controls label { flex-basis: 100%; }" in mobile
    assert '<option value="unified">Unificado</option>' in html
    assert 'aria-labelledby="diffTitle"' in html


def test_explicit_line_breaks_and_markdown_hard_breaks():
    from app.document_diff import paragraphs
    text = "Título" + chr(92) + "\nPrimeira linha" + chr(92) + "\nSegunda linha"
    assert paragraphs(text) == ["Título", "Primeira linha", "Segunda linha"]
    assert paragraphs("Título\r\nPrimeira linha\r\nSegunda linha") == paragraphs(text)
    result = compare_text(text, text.replace("Segunda", "Terceira"))
    assert len(result["rows"]) == 3
    assert result["counts"]["changed"] == 1
    assert result["rows"][2]["type"] == "changed"
