"""跨布局的实体键与引用维护；截图变更委托资源模块。"""

import json

from loguru import logger

import lvjiang.core.layout.screenshots as screenshots

from ..config.resolver import get_resolver
from ..scene.definition import (
    register_layout_cascade_hooks as _register_layout_cascade_hooks,
)
from .config import (
    load_layout_doc,
    load_layout_entries,
    validate_layout_key,
)
from .models import Layout
from .storage import (
    _enumerate_scene_files,
    _resolve_layout_entry,
    _scene_rel,
)


def rename_layout_scene_key(layout_name: str, old_key: str, new_key: str,
                           group: str = ""):
    """重命名单个布局下某场景的 JSON 文件（内容不变，仅改文件名）

    ``group`` 是场景改名前所在分组，必须由调用方给出：场景 key 改完之后注册表
    里已经没有旧 key，``_scene_rel`` 按名字推出来的是平铺根目录，分组化之后的
    坐标文件会永远留在原处（新 key 没有坐标、旧文件成了谁也认领不了的孤儿）。
    """
    if old_key == new_key:
        return
    resolver = get_resolver()
    base = f"layouts/{validate_layout_key(layout_name)}"
    old_rel = f"{base}/{group}/{old_key}.json" if group else f"{base}/{old_key}.json"
    new_rel = f"{base}/{group}/{new_key}.json" if group else f"{base}/{new_key}.json"
    old_path = resolver.resolve_read(old_rel)
    if old_path and old_path.exists():
        content = old_path.read_text(encoding="utf-8")
        resolver.write_entity(new_rel, content)
        resolver.delete_entity(old_rel)
        logger.info(f"布局场景文件已重命名: {old_key}.json -> {new_key}.json ({layout_name})")


def rename_scene_across_all_layouts(old_key: str, new_key: str,
                                    group: str = "") -> None:
    """遍历所有布局，重命名场景 JSON 文件 + 截图文件

    ``group`` 见 :func:`rename_layout_scene_key`，由场景注册表在改名时给出。
    """
    if old_key == new_key:
        return
    for layout_name in load_layout_entries():
        rename_layout_scene_key(layout_name, old_key, new_key, group)
    screenshots.rename_scene_screenshots(old_key, new_key)


def move_scene_group_across_all_layouts(
        scene_key: str, old_group: str, new_group: str) -> None:
    """场景换组后，把所有布局下的坐标文件移到新分组子目录。

    坐标路径是 ``layouts/{layout}/{group}/{scene}.json``，目录即归属——场景
    换组不改这里的路径，坐标就永远留在旧分组目录里成为孤儿。逐布局做
    写新删旧；单布局失败记 error 并继续，不阻断其余布局的级联。
    """
    if old_group == new_group:
        return
    resolver = get_resolver()
    for layout_name in load_layout_entries():
        old_rel = f"layouts/{layout_name}/{old_group}/{scene_key}.json"
        new_rel = f"layouts/{layout_name}/{new_group}/{scene_key}.json"
        source = resolver.resolve_read(old_rel)
        if source is None:
            continue
        try:
            layer = resolver.local_only_layer(old_rel)
            content = source.read_text(encoding="utf-8")
            resolver.write_entity(new_rel, content, layer=layer)
            resolver.delete_entity(old_rel, layer=layer)
            logger.info(
                f"布局坐标已随场景换组移动: {old_rel} -> {new_rel}")
        except Exception as exc:  # noqa: BLE001
            logger.error(
                f"布局坐标级联移动失败（该布局保持原状）: {old_rel}: {exc}")


def delete_scene_across_all_layouts(scene_key: str):
    """彻底删除所有布局中的场景 JSON 及该场景的全部视图截图。"""
    resolver = get_resolver()
    for layout_name in load_layout_entries():
        resolver.delete_entity(_scene_rel(layout_name, scene_key))
    screenshots_base = screenshots.get_screenshots_root()
    if screenshots_base.exists():
        for layout_dir in screenshots_base.iterdir():
            if not layout_dir.is_dir():
                continue
            for extension in screenshots._SCREENSHOT_EXTENSIONS:
                candidates = [layout_dir / f"{scene_key}.{extension}"]
                candidates.extend(layout_dir.glob(f"{scene_key}__*.{extension}"))
                for path in candidates:
                    if path.is_file():
                        path.unlink()
                        logger.info(f"场景截图已删除: {path}")
            meta = screenshots._load_screenshot_meta(layout_dir.name)
            changed = False
            for field in ("active", "format"):
                values = meta.get(field, {})
                if scene_key in values:
                    del values[scene_key]
                    changed = True
            if changed:
                screenshots._save_screenshot_meta(layout_dir.name, meta)


def retarget_reference_positions(
    old_scene: str, new_scene: str,
    old_entity: str = "", new_entity: str = "",
) -> list[str]:
    """把各布局里针对某条引用的「自定义摆放位置」改指到新地址。

    ``reference_positions`` 按 (目标场景, 源场景, 源实体) 三元组匹配（见
    :func:`storage._expand_scene_references`）。源实体改名/搬家、或源场景 key
    改名之后，下游那份 x/y 覆盖再也匹配不上：源坐标一动，引用项就静默跳回源
    位置，用户在目标场景里摆好的位置白摆。

    ``old_entity`` 为空表示只换场景（场景 key 改名），实体名保持不变。
    返回实际改动过的场景目录名。
    """
    target_entity = new_entity or old_entity
    if (old_scene, old_entity) == (new_scene, target_entity):
        return []
    changed: list[str] = []
    visited: set[str] = set()
    doc = load_layout_doc().get("layouts", {})
    for layout_name in load_layout_entries():
        resolved = _resolve_layout_entry(doc, layout_name)
        # 别名布局与根布局共用同一批场景文件，只处理一次
        scene_dir = resolved[1] if resolved else layout_name
        if scene_dir in visited:
            continue
        visited.add(scene_dir)
        if _retarget_positions_in_dir(
                scene_dir, old_scene, new_scene, old_entity, target_entity):
            changed.append(scene_dir)
    return changed


def _retarget_positions_in_dir(scene_dir: str, old_scene: str, new_scene: str,
                               old_entity: str, new_entity: str) -> bool:
    """在一个布局目录下逐场景文件改写引用位置；返回是否有改动。"""
    resolver = get_resolver()
    changed = False
    for scene_key in _enumerate_scene_files(scene_dir):
        rel = _scene_rel(scene_dir, scene_key)
        path = resolver.resolve_read(rel)
        if path is None:
            continue
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except Exception as exc:  # noqa: BLE001 — 单个文件坏了不阻断其余场景
            logger.error(f"读取布局场景文件失败 {rel}: {exc}")
            continue
        rows = data.get("reference_positions")
        if not isinstance(rows, list):
            continue
        touched = False
        for row in rows:
            if not isinstance(row, dict) or row.get("scene") != old_scene:
                continue
            if old_entity and row.get("entity") != old_entity:
                continue
            row["scene"] = new_scene
            if old_entity:
                row["entity"] = new_entity
            touched = True
        if not touched:
            continue
        resolver.write_entity(rel, json.dumps(data, ensure_ascii=False, indent=2))
        logger.info(
            f"布局 {scene_dir} 场景 {scene_key} 的引用位置已改指: "
            f"{old_scene}.{old_entity or '*'} -> {new_scene}.{new_entity or '*'}")
        changed = True
    return changed


def rename_item_key_across_all_layouts(scene_key: str, kind: str, old_key: str, new_key: str):
    """遍历所有布局，重命名指定场景下某实例的 key

    Args:
        scene_key: 场景 key
        kind: 实例类型 ("region" | "point" | "panel")
        old_key: 旧 key
        new_key: 新 key

    对于 point 重命名，同步更新 Arrow 的 from_key/to_key 引用。
    """
    if old_key == new_key:
        return
    for layout_name in load_layout_entries():
        _rename_layout_item_key(layout_name, scene_key, kind, old_key, new_key)


def _rename_layout_item_key(layout_name: str, scene_key: str, kind: str, old_key: str, new_key: str):
    """重命名单个布局中某场景下指定类型实例的 key"""
    resolver = get_resolver()
    scene_rel = _scene_rel(layout_name, scene_key)
    scene_path = resolver.resolve_read(scene_rel)
    if scene_path is None or not scene_path.exists():
        return  # 该布局下没有此场景的文件，跳过

    # 加载场景 JSON
    try:
        data = json.loads(scene_path.read_text(encoding="utf-8"))
    except Exception as e:
        logger.error(f"加载布局场景文件失败 {scene_path}: {e}")
        return

    changed = False

    if kind == "region":
        for region in data.get("regions", []):
            if region.get("key") == old_key:
                region["key"] = new_key
                changed = True

    elif kind == "point":
        for point in data.get("points", []):
            if point.get("key") == old_key:
                point["key"] = new_key
                changed = True
        # 同步更新 Arrow 的 from_key/to_key 引用
        for arrow in data.get("arrows", []):
            if arrow.get("from_key") == old_key:
                arrow["from_key"] = new_key
                changed = True
            if arrow.get("to_key") == old_key:
                arrow["to_key"] = new_key
                changed = True

    elif kind == "panel":
        for panel in data.get("panels", []):
            if panel.get("key") == old_key:
                panel["key"] = new_key
                changed = True

    else:
        logger.warning(f"未知的实例类型: {kind}")
        return

    if changed:
        resolver.write_entity(scene_rel, json.dumps(data, ensure_ascii=False, indent=2))
        logger.info(f"布局 {layout_name} 场景 {scene_key} 中 {kind} key 重命名: {old_key} -> {new_key}")


def delete_item_key_across_all_layouts(
    scene_key: str, kind: str, key: str,
) -> list[str]:
    """遍历所有布局，删除指定场景下某实例的坐标记录，返回改动过的布局名。

    删定义只改场景 YAML，布局 JSON 里的坐标不跟着走。加载期虽有
    :func:`_drop_orphan_coords` 兜底，但那只清内存：没打开过的布局文件里
    那条记录会一直躺着，直到有人恰好加载并保存了那套布局。更糟的是**同名
    重建**——回头新建一个同 key 的实体，旧坐标会直接被当成它的坐标，位置
    莫名其妙还完全静默。

    删 point 连带删掉以它为端点的 arrow：端点没了的 arrow 既画不出来也跑
    不了，留着就是下一条残留。
    """
    changed = []
    for layout_name in load_layout_entries():
        if _delete_layout_item_key(layout_name, scene_key, kind, key):
            changed.append(layout_name)
    return changed


def _delete_layout_item_key(layout_name: str, scene_key: str, kind: str,
                            key: str) -> bool:
    """删除单个布局中某场景下指定类型实例的坐标记录"""
    table = {"region": "regions", "point": "points", "panel": "panels"}.get(kind)
    if table is None:
        logger.warning(f"未知的实例类型: {kind}")
        return False
    resolver = get_resolver()
    scene_rel = _scene_rel(layout_name, scene_key)
    scene_path = resolver.resolve_read(scene_rel)
    if scene_path is None or not scene_path.exists():
        return False  # 该布局下没有此场景的文件，跳过
    try:
        data = json.loads(scene_path.read_text(encoding="utf-8"))
    except Exception as e:
        logger.error(f"加载布局场景文件失败 {scene_path}: {e}")
        return False

    items = data.get(table, [])
    kept = [item for item in items if item.get("key") != key]
    changed = len(kept) != len(items)
    if changed:
        data[table] = kept
    if kind == "point":
        arrows = data.get("arrows", [])
        kept_arrows = [
            a for a in arrows
            if a.get("from_key") != key and a.get("to_key") != key
        ]
        if len(kept_arrows) != len(arrows):
            data["arrows"] = kept_arrows
            changed = True

    if changed:
        resolver.write_entity(
            scene_rel, json.dumps(data, ensure_ascii=False, indent=2))
        logger.info(
            f"布局 {layout_name} 场景 {scene_key} 中已删除 {kind} 坐标: {key}")
    return changed




# ─── 跨场景迁移 ──────────────────────────────────────────

def migrate_layout_item(layout: Layout, source: str, target: str, kind: str, key: str) -> bool:
    """将布局中指定 key 的 region/point/panel 从 source 场景迁移到 target 场景

    kind="point" 时联动处理箭头：
    - source 中 from_key == key 的箭头随点迁移到 target
    - source 中 to_key == key 的箭头烘焙为绝对坐标，避免悬空引用
    - 随迁箭头的终点若指向**留守在 source 的另一个点**，同样先烘焙成绝对
      坐标：目标场景里没有那个点，带着 to_key 走就是一条悬空引用

    Returns:
        是否发生了改动
    """
    if kind == "region":
        source_regions = layout.get_scene_regions(source)
        region = next((r for r in source_regions if r.key == key), None)
        if region is None:
            return False
        layout.set_scene_regions(
            source, [r for r in source_regions if r.key != key])
        # target 已有同 key 的陈旧项先移除
        target_regions = [
            r for r in layout.get_scene_regions(target) if r.key != key]
        target_regions.append(region)
        layout.set_scene_regions(target, target_regions)
        return True

    if kind == "point":
        source_points = layout.get_scene_points(source)
        point = next((p for p in source_points if p.key == key), None)
        if point is None:
            return False
        layout.set_scene_points(
            source, [p for p in source_points if p.key != key])
        target_points = [
            p for p in layout.get_scene_points(target) if p.key != key]
        target_points.append(point)
        layout.set_scene_points(target, target_points)
        # 箭头联动：from_key 随迁，to_key 烘焙为绝对坐标
        src_arrows = layout.get_scene_arrows(source)
        moved = [a for a in src_arrows if a.from_key == key]
        remain = [a for a in src_arrows if a.from_key != key]
        for a in remain:
            if a.to_key == key:
                a.to_key = None
                a.to_cx_ratio = point.cx_ratio
                a.to_cy_ratio = point.cy_ratio
        # 随迁箭头：终点指向留守源场景的另一个点时，先把那个点的坐标烘进箭头。
        # 不烘就走 = 目标场景里凭空多出一条指向不存在点的方向，静态检查在
        # 执行前就会把它拦下来，用户还得回头手工修一遍。
        for a in moved:
            if a.to_key is None or a.to_key == key:
                # 绝对态端点无需处理；自环两端一起搬走，to_key 仍然有效
                continue
            stay_point = next(
                (p for p in source_points if p.key == a.to_key), None)
            if stay_point is None:
                # 迁移前就已经是悬空引用，不在这里编造坐标
                logger.warning(
                    f"迁移方向「{a.key}」的终点 {a.to_key} 在源场景不存在，"
                    f"保持原样（源场景本身已悬空）")
                continue
            a.to_key = None
            a.to_cx_ratio = stay_point.cx_ratio
            a.to_cy_ratio = stay_point.cy_ratio
        layout.set_scene_arrows(source, remain)
        if moved:
            moved_keys = {a.key for a in moved}
            dst_arrows = [a for a in layout.get_scene_arrows(target) if a.key not in moved_keys]
            dst_arrows.extend(moved)
            layout.set_scene_arrows(target, dst_arrows)
        return True

    if kind == "panel":
        source_panels = layout.get_scene_panels(source)
        panel = next((p for p in source_panels if p.key == key), None)
        if panel is None:
            return False
        layout.set_scene_panels(
            source, [p for p in source_panels if p.key != key])
        target_panels = [
            p for p in layout.get_scene_panels(target) if p.key != key]
        target_panels.append(panel)
        layout.set_scene_panels(target, target_panels)
        return True

    raise ValueError(f"未知迁移类型: {kind}")


_register_layout_cascade_hooks(
    move_scene_group=move_scene_group_across_all_layouts,
    rename_scene=rename_scene_across_all_layouts,
    retarget_references=retarget_reference_positions,
)
