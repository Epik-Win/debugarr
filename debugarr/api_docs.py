"""Debugarr's OpenAPI document and the API reference page."""
from __future__ import annotations

import html
import json
from pathlib import Path

from . import __version__

OPENAPI_PATH = Path(__file__).with_name("openapi.json")
DEFAULT_SEERR_WEBHOOK_PATH = "/debugarr/seerr-webhook"

# Swagger UI comes from a CDN at one exact version; the integrity values make
# the browser refuse any file that differs from it.
SWAGGER_UI = "https://cdn.jsdelivr.net/npm/swagger-ui-dist@5.36.0"
SWAGGER_UI_FILES = {
    "swagger-ui.css": "sha384-z/AtSaOHGn5MJ5auAHXUypohywlIWLBZo1jeGmhdpVIbCnFhxAH92cwdV41oyINc",
    "swagger-ui-bundle.js": "sha384-fUpRgC19yPykTqzdrUbdAg8NTiu16NEKf9U12J+IJWCg8/1mEI8f2+PEIz60Wyd+",
    "swagger-ui-standalone-preset.js": "sha384-My2aDM4r2Mbm3ybHcubKm9O9U8FEjvF/O5nGvE9YK5dzqOTbWEKa79RPJ1krdMaF",
}


def load_openapi_document(seerr_webhook_path: str) -> dict:
    """The OpenAPI document, with this version and the configured webhook path."""
    document = json.loads(OPENAPI_PATH.read_text(encoding="utf-8"))
    document["info"]["version"] = __version__
    paths = document["paths"]
    webhook = paths.pop(DEFAULT_SEERR_WEBHOOK_PATH)
    configured_path = seerr_webhook_path.strip() or DEFAULT_SEERR_WEBHOOK_PATH
    if not configured_path.startswith("/"):
        configured_path = f"/{configured_path}"
    paths[configured_path] = webhook
    return document


def endpoint_table(document: dict) -> str:
    """Every operation as an HTML table: the reference that needs no network."""
    rows = []
    for path, item in document["paths"].items():
        for method, operation in item.items():
            if method == "parameters":
                continue
            rows.append(
                f"<tr><td><code>{html.escape(method.upper())}</code></td>"
                f"<td><code>{html.escape(path)}</code></td>"
                f"<td>{html.escape(operation.get('summary', ''))}</td></tr>"
            )
    return "<table><thead><tr><th>Method</th><th>Path</th><th>What it does</th></tr></thead><tbody>" \
           + "".join(rows) + "</tbody></table>"


def swagger_ui_html(document: dict) -> str:
    """The API reference. It lists every operation by itself; where the
    browser can load Swagger UI, the interactive version replaces the list."""
    def tag(name: str) -> str:
        url, integrity = f"{SWAGGER_UI}/{name}", SWAGGER_UI_FILES[name]
        if name.endswith(".css"):
            return f'<link rel="stylesheet" href="{url}" integrity="{integrity}" crossorigin="anonymous">'
        return f'<script src="{url}" integrity="{integrity}" crossorigin="anonymous"></script>'

    return f"""<!doctype html>
<html lang="en">
  <head>
    <meta charset="utf-8">
    <meta name="viewport" content="width=device-width, initial-scale=1">
    <title>Debugarr API</title>
    {tag("swagger-ui.css")}
    <style>
      #reference {{ font: 15px/1.5 system-ui, sans-serif; max-width: 60rem; margin: 2rem auto; padding: 0 1rem; }}
      #reference table {{ border-collapse: collapse; width: 100%; }}
      #reference th, #reference td {{ text-align: left; padding: .35rem .6rem; border-bottom: 1px solid #8884; }}
    </style>
  </head>
  <body>
    <div id="swagger-ui"></div>
    <div id="reference">
      <h1>Debugarr API {html.escape(document["info"]["version"])}</h1>
      <p>Send your key as <code>Authorization: Bearer &lt;key&gt;</code> or <code>X-API-Key</code>.
         The full description is the <a href="/api/openapi.json">OpenAPI document</a>.</p>
      {endpoint_table(document)}
    </div>
    {tag("swagger-ui-bundle.js")}
    {tag("swagger-ui-standalone-preset.js")}
    <script>
      window.onload = () => {{
        if (!window.SwaggerUIBundle || !window.SwaggerUIStandalonePreset) return;
        document.getElementById("reference").hidden = true;
        SwaggerUIBundle({{
          url: "/api/openapi.json",
          dom_id: "#swagger-ui",
          deepLinking: true,
          presets: [SwaggerUIBundle.presets.apis, SwaggerUIStandalonePreset],
          layout: "StandaloneLayout"
        }});
      }};
    </script>
  </body>
</html>"""
