from providers.telegram_provider import TelegramProvider


def make_provider():
    provider = object.__new__(TelegramProvider)
    provider.api_base = "http://127.0.0.1:18081"
    provider.messages = []
    provider._send_text = lambda chat_id, text: provider.messages.append((chat_id, text))
    return provider


def test_telegram_block_allow_calls_workbench(monkeypatch):
    provider = make_provider()
    request = {}

    class Response:
        def raise_for_status(self):
            return None

    def post(url, **kwargs):
        request.update(url=url, **kwargs)
        return Response()

    monkeypatch.setattr("providers.telegram_provider.requests.post", post)

    assert provider._handle_block_command("chat-1", "/block blocker-1 allow 已确认") is True
    assert request == {
        "url": "http://127.0.0.1:18081/api/workbench/blockers/blocker-1/respond",
        "json": {"approved": True, "value": "已确认"},
        "timeout": 20,
    }
    assert provider.messages == [("chat-1", "✅ 阻塞已处理\n已允许，Pi 将继续执行")]


def test_telegram_block_command_ignores_other_messages():
    provider = make_provider()

    assert provider._handle_block_command("chat-1", "状态") is False
    assert provider.messages == []


def test_telegram_blocks_lists_confirmation_commands(monkeypatch):
    provider = make_provider()

    class Response:
        def raise_for_status(self):
            return None

        def json(self):
            return {
                "items": [
                    {
                        "title": "测试任务",
                        "blocker": {
                            "id": "blocker-1",
                            "title": "危险命令确认",
                            "message": "rm -f /tmp/test",
                        },
                    }
                ]
            }

    monkeypatch.setattr("providers.telegram_provider.requests.get", lambda *args, **kwargs: Response())

    assert provider._handle_block_command("chat-1", "/blocks") is True
    assert "具体内容：rm -f /tmp/test" in provider.messages[0][1]
    assert "/block blocker-1 allow" in provider.messages[0][1]
