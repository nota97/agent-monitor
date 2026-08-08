from services.security_service import find_forbidden_keyword, is_allowed_user


def test_forbidden_keyword():
    assert find_forbidden_keyword("please sudo reboot") == "shutdown" or find_forbidden_keyword("please sudo reboot") == "reboot" or find_forbidden_keyword("please sudo reboot") == "sudo"
    assert find_forbidden_keyword("分析订单模块") is None


def test_file_helper_allowed():
    assert is_allowed_user("filehelper") is True
