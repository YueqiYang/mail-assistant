from chat_settings import model_failure_message


def test_model_access_is_distinct_from_login_and_quota():
    denied = model_failure_message(b'{"error":{"code":"model_not_found","message":"private response"}}')
    quota = model_failure_message(b'{"code":"usage_limit_reached","details":"private response"}')
    login = model_failure_message(b'{"code":"token_expired","token":"private response"}')
    assert '权限' in denied and 'CLI' in denied
    assert '额度已用尽' in quota and '补查不会增加' in quota
    assert '重新登录' in login and '无需重新授权 Google' in login
    assert all('private response' not in text for text in (denied, quota, login))


def test_unknown_error_never_echoes_stderr():
    assert 'PRIVATE_PROMPT' not in model_failure_message(b'unknown PRIVATE_PROMPT')
