import os

import pytest

from runner.billing import ApiKey, check_mode

KEY = "sk-ant-api03-" + "a" * 40


def keyfile(tmp_path, mode=0o600, text=KEY):
    p = tmp_path / "anthropic.key"
    p.write_text(text + "\n")
    os.chmod(p, mode)
    return p


def test_subscription_blanks_the_key_variables(tmp_path):
    k = ApiKey(tmp_path / "absent")
    assert k.env("subscription") == {"ANTHROPIC_API_KEY": "", "ANTHROPIC_AUTH_TOKEN": ""}
    assert check_mode(None) == "subscription"
    with pytest.raises(ValueError):
        check_mode("free")


def test_api_env_comes_only_from_a_private_key_file(tmp_path):
    k = ApiKey(keyfile(tmp_path))
    assert k.status() == {"available": True, "problem": None, "fallback": False}
    assert k.env("api") == {"ANTHROPIC_API_KEY": KEY, "ANTHROPIC_AUTH_TOKEN": ""}


def test_the_fallback_key_is_slot_1_and_checked_like_the_main_one(tmp_path):
    main = keyfile(tmp_path)
    fb = tmp_path / "anthropic-fallback.key"
    k = ApiKey(main, fb)
    assert not k.has(1) and k.status()["fallback"] is False
    with pytest.raises(ValueError):
        k.env("api", 1)
    other = "sk-ant-api03-" + "b" * 40
    fb.write_text(other + "\n")
    os.chmod(fb, 0o644)
    assert not k.has(1)                                 # readable by others: refused like the main key
    os.chmod(fb, 0o600)
    assert k.has(1) and k.status()["fallback"] is True
    assert k.env("api", 1)["ANTHROPIC_API_KEY"] == other and k.env("api")["ANTHROPIC_API_KEY"] == KEY
    assert not ApiKey(main).has(1)


@pytest.mark.parametrize("mode,text", [(0o644, KEY), (0o640, KEY), (0o600, "not-a-key"), (0o600, "")])
def test_a_loose_or_malformed_key_file_is_refused_without_leaking_the_key(tmp_path, mode, text):
    k = ApiKey(keyfile(tmp_path, mode, text))
    st = k.status()
    assert st["available"] is False and KEY not in str(st)
    with pytest.raises(ValueError) as e:
        k.env("api")
    assert KEY not in str(e.value)


def test_missing_file_and_symlink_are_refused(tmp_path):
    assert ApiKey(tmp_path / "none").status()["available"] is False
    real = keyfile(tmp_path)
    link = tmp_path / "link.key"
    link.symlink_to(real)
    assert ApiKey(link).status()["available"] is False
