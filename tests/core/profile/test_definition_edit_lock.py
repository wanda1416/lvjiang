"""定义保存必须在锁内重读。两个写入都要留下，外部改文件后下一次读取能看见。"""
from __future__ import annotations

import threading

from lvjiang.core.profile import schema as profile_schema
from lvjiang.core.profile.models import KeyDef
from lvjiang.core.profile.schema import (
    ProfileSchema,
    edit_profile_config,
    get_profile_config,
    save_profile_config,
)


def _names() -> set[str]:
    return {item.key for item in get_profile_config().get_keys_by_model("quota")}


def test_two_editors_both_keep_their_keys():
    save_profile_config(ProfileSchema(keys_by_model={
        "quota": [KeyDef(key="base", label="基")],
    }))
    first_inside = threading.Event()
    release_first = threading.Event()
    errors: list[BaseException] = []

    def first() -> None:
        try:
            with edit_profile_config() as edit:
                first_inside.set()
                assert release_first.wait(5)
                edit.schema.keys_by_model["quota"].append(
                    KeyDef(key="from_first", label="一"))
        except BaseException as exc:  # noqa: BLE001 - 断言失败要带回主线程
            errors.append(exc)

    def second() -> None:
        try:
            assert first_inside.wait(5)
            with edit_profile_config() as edit:
                keys = [item.key for item in edit.schema.get_keys_by_model("quota")]
                assert "from_first" in keys
                edit.schema.keys_by_model["quota"].append(
                    KeyDef(key="from_second", label="二"))
        except BaseException as exc:  # noqa: BLE001
            errors.append(exc)

    foreground = threading.Thread(target=first)
    background = threading.Thread(target=second)
    foreground.start()
    assert first_inside.wait(5)
    background.start()
    background.join(0.05)
    release_first.set()
    foreground.join(5)
    background.join(5)

    assert errors == []
    assert foreground.is_alive() is False
    assert background.is_alive() is False
    assert _names() == {"base", "from_first", "from_second"}


def test_external_write_is_visible_on_the_next_read():
    save_profile_config(ProfileSchema(keys_by_model={
        "quota": [KeyDef(key="old", label="旧")],
    }))
    assert get_profile_config().get_key("old") is not None
    path = profile_schema._PROFILE_PATH
    text = path.read_text(encoding="utf-8").replace("old", "fresh_key_name")
    path.write_text(text, encoding="utf-8")

    assert get_profile_config().get_key("fresh_key_name") is not None
    assert get_profile_config().get_key("old") is None
