from providers.telegram_provider import TelegramProvider


def make_provider():
    provider = object.__new__(TelegramProvider)
    provider.api_base = "http://127.0.0.1:18081"
    provider.messages = []
    provider._send_text = lambda chat_id, text: provider.messages.append((chat_id, text))
    return provider


def test_telegram_reviews_lists_pending_review_summary(monkeypatch):
    provider = make_provider()

    class Response:
        def raise_for_status(self):
            return None

        def json(self):
            return {
                "items": [
                    {"id": "review-1", "status": "review", "title": "修复表单", "result_summary": "已完成配置调整"},
                    {"id": "done-1", "status": "done", "title": "已完成任务"},
                ]
            }

    monkeypatch.setattr("providers.telegram_provider.requests.get", lambda *args, **kwargs: Response())

    assert provider._handle_review_command("chat-1", "/reviews") is True
    message = provider.messages[0][1]
    assert "修复表单" in message
    assert "已完成配置调整" in message
    assert "/review review-1" in message


def test_telegram_review_detail_includes_summary_and_changed_files(monkeypatch):
    provider = make_provider()

    class Response:
        def raise_for_status(self):
            return None

        def json(self):
            return {
                "id": "review-1",
                "status": "review",
                "title": "修复表单",
                "result_summary": "已完成配置调整",
                "diff_summary": "1 file changed",
                "changed_files": ["src/form.ts"],
            }

    monkeypatch.setattr("providers.telegram_provider.requests.get", lambda *args, **kwargs: Response())

    assert provider._handle_review_command("chat-1", "/review review-1") is True
    message = provider.messages[0][1]
    assert "完成报告" in message
    assert "1 file changed" in message
    assert "src/form.ts" in message
    assert "已截断" not in message
    assert "改动较大" not in message


def test_telegram_review_detail_flags_truncated_and_large_diff(monkeypatch):
    provider = make_provider()
    stat_lines = [f" src/module/file{index}.ts | 40 ++++++++++----------" for index in range(60)]
    stat_lines.append(" 60 files changed, 1800 insertions(+), 600 deletions(-)")
    diff_summary = "\n".join(stat_lines)

    class Response:
        def raise_for_status(self):
            return None

        def json(self):
            return {
                "id": "review-2",
                "status": "review",
                "title": "大改动任务",
                "result_summary": "已完成",
                "diff_summary": diff_summary,
                "changed_files": [f"src/module/file{index}.ts" for index in range(60)],
            }

    monkeypatch.setattr("providers.telegram_provider.requests.get", lambda *args, **kwargs: Response())

    assert provider._handle_review_command("chat-1", "/review review-2") is True
    message = provider.messages[0][1]
    assert "代码变更摘要已截断" in message
    assert "60 files changed" in message
    assert "建议到工作台网页复核完整 diff" in message
    assert "改动文件（60 个）" in message
