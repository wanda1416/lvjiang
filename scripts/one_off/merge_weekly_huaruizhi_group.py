"""一次性数据脚本：新增「刷花蕊织」配置组（渡尘墟 + 江湖弈两个任务）。

跑完之后即可删除：它只往运行态快照里写三个组定义/草稿/跳过声明，
没有任何生产代码依赖它。用法（仓库根、.venv 解释器）：

    .venv\\Scripts\\python.exe scripts\\one_off\\merge_weekly_huaruizhi_group.py
"""
from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src"))

from lvjiang.core.users.document import set_user_skipped_task  # noqa: E402
from lvjiang.runtime.batch.config import (  # noqa: E402
    BatchConfigItem,
    BatchWorkflows,
    mutate_batch_config,
)
from lvjiang.runtime.batch.run import (  # noqa: E402
    BatchSelection,
    load_draft,
    save_draft,
)

GROUP_NAME = "刷花蕊织"
TASKS = ["weekly_duchenxu", "weekly_jianghuyi"]
USERS = [
    "蔡元君", "宛元芷", "寒铁岚", "刁刁白", "江鸢盈", "速行一", "叶江湳",
    "宛元汀", "刁刁青", "寒铁铸", "江鸢琳", "引和意", "宛元钰", "江鸢倾",
    "寒铁妍", "江鸢傾", "刁刁蓝", "漾漾颂冬", "楚湘菱",
]
ACCOUNTS = [
    "蔡元君", "宛元芷", "寒铁岚", "刁刁白",
    "江鸢盈", "速行一", "叶江湳", "漾漾颂冬",
]
SORT_KEY = "zhige_of_week"
#: 两个差异用户只在江湖弈名单里，渡尘墟要跳过
SKIP_ON_DUCHENXU = ["漾漾颂冬", "楚湘菱"]

SOURCE_GROUP_IDS = {
    "duchenxu": "de709014c81b47339ad301def0f32a17",
    "jianghuyi": "4a7e47931dc49dfa4a770270ac7afcfc",
}


def main() -> int:
    created: dict = {}

    def build(config) -> None:
        if any(item.name == GROUP_NAME for item in config.configs.values()):
            raise SystemExit(f"配置组「{GROUP_NAME}」已存在，脚本不再重复创建")
        source = config.configs.get(SOURCE_GROUP_IDS["jianghuyi"])
        if source is None:
            raise SystemExit("找不到「刷江湖奕」配置组，先确认 batch.json")
        item = BatchConfigItem(
            name=GROUP_NAME,
            task_ids=list(TASKS),
            usernames=list(USERS),
            default_task_ids=list(TASKS),
            default_usernames=list(USERS),
            default_units={
                key: list(value) for key, value in source.default_units.items()
            },
            execution_unit_key="account",
            profile_sort_key=SORT_KEY,
            profile_sort_direction="asc",
            workflows=BatchWorkflows(**source.workflows.to_dict()),
            skip_lifecycle_for_single_item=source.skip_lifecycle_for_single_item,
        )
        config.add(item)
        created["id"] = item.id

    mutate_batch_config(build)
    group_id = created["id"]

    draft = load_draft(SOURCE_GROUP_IDS["duchenxu"])
    draft.tasks = BatchSelection(order=list(TASKS), checked=list(TASKS))
    draft.units["account"] = BatchSelection(
        order=list(ACCOUNTS), checked=list(ACCOUNTS))
    draft.rounds = 100
    draft.unattended = False
    draft.allow_portrait = True
    draft.workflow_params["prepare_item"] = {
        "profile_key": SORT_KEY,
        "max_roll_account": 50,
        "skip_online_role": False,
        "online_role_max_wait": 480,
        "allow_restart_app": True,
    }
    draft.workflow_params.setdefault("finish_item", {"stop_app": True})
    draft.workflow_params.setdefault("recover_unattended", {"max_roll_account": 50})
    save_draft(group_id, draft)

    for username in SKIP_ON_DUCHENXU:
        set_user_skipped_task(username, "weekly_duchenxu", True)

    print(f"group_id={group_id}")
    print(f"tasks={TASKS} sort_key={SORT_KEY} units={len(ACCOUNTS)} users={len(USERS)}")
    print(f"skipped weekly_duchenxu: {SKIP_ON_DUCHENXU}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
