from services import redmine_service


def test_resolve_issue_omits_time_fields_when_hours_are_missing(monkeypatch):
    calls = []

    class Client:
        def __enter__(self):
            return self

        def __exit__(self, *_):
            pass

        def call_tool(self, name, arguments):
            calls.append((name, arguments))
            return {"preview_token": "token"} if name.startswith("preview_") else {"changed": True}

    monkeypatch.setattr(redmine_service, "RedmineMcpClient", Client)

    redmine_service.resolve_issue(216970, "验证通过", None)

    arguments = calls[1][1]
    assert "hours" not in arguments
    assert "time_comments" not in arguments
