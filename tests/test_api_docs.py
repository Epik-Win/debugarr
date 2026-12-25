import unittest

from debugarr.api_docs import load_openapi_document, swagger_ui_html


class ApiDocsTests(unittest.TestCase):
    def test_openapi_lists_api_routes_and_authentication(self):
        document = load_openapi_document("/debugarr/seerr-webhook")

        self.assertEqual(document["openapi"], "3.0.3")
        self.assertIn("/api/bugs", document["paths"])
        self.assertIn("/api/notify", document["paths"])
        self.assertIn("/api/reviews/{review_id}/withdraw", document["paths"])
        self.assertIn("/api/bugs/{bug_id}/resolve", document["paths"])
        self.assertIn("/api/issues", document["paths"])
        self.assertIn("/api/issues/batch", document["paths"])
        self.assertIn("/api/issues/{source}/{issue_id}/result", document["paths"])
        issue = document["components"]["schemas"]["IssueRequest"]
        self.assertEqual(issue["required"], ["source", "issue_id", "title", "problem"])
        notification = document["components"]["schemas"]["NotificationRequest"]
        self.assertEqual(notification["properties"]["expires_in_hours"]["maximum"], 720)
        self.assertIn("X-API-Key", {
            scheme.get("name")
            for scheme in document["components"]["securitySchemes"].values()
        })

    def test_openapi_uses_configured_webhook_path(self):
        document = load_openapi_document("/hooks/seerr")

        self.assertIn("/hooks/seerr", document["paths"])
        self.assertNotIn("/debugarr/seerr-webhook", document["paths"])

    def test_swagger_ui_loads_the_local_openapi_document(self):
        page = swagger_ui_html(load_openapi_document("/debugarr/seerr-webhook"))

        self.assertIn("swagger-ui-dist@5.", page)
        self.assertEqual(page.count('integrity="sha384-'), 3)
        self.assertIn('url: "/api/openapi.json"', page)
        # The list of operations is in the page itself, for when the CDN can't be reached.
        self.assertIn("<code>/api/issues/batch</code>", page)


if __name__ == "__main__":
    unittest.main()
