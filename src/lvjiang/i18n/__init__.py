"""国际化支持（i18n）—— 翻译加载与查询

翻译文件分层加载：
  - 主体：config/i18n/{lang}.yaml（启动时加载）
  - 插件：AppHooks.i18n_directory 声明的插件自带目录（外置插件），
    或内置插件的 config/i18n/apps/{app_name}/{lang}.yaml
tr(text) 以中文原文为 key 查找翻译，找不到则返回原文。
"""
from __future__ import annotations

import pathlib
from collections.abc import Callable
from pathlib import Path
from typing import TYPE_CHECKING

import yaml
from loguru import logger

if TYPE_CHECKING:
    from PyQt6.QtCore import QTranslator

from ..core.paths import get_config_i18n_dir

# ── 全局状态 ──
_translations: dict[str, str] = {}   # 扁平化翻译表：中文原文 → 译文
_current_language: str = "zh_CN"
_loaded_app_i18n: set[str] = set()   # 已加载插件翻译的集合（幂等保护）
_qt_translator: QTranslator | None = None
#: 指定语言查询用的缓存（语言代码 → 扁平表），见 tr_in()。
_language_tables: dict[str, dict[str, str]] = {}


def init_i18n(language: str | None = None) -> str:
    """初始化 i18n，加载翻译文件。

    Args:
        language: 语言代码（如 "zh_CN"、"en_US"），None 表示读取用户配置。

    Returns:
        实际加载的语言代码。
    """
    global _current_language, _translations, _loaded_app_i18n

    if language is None or language == "auto":
        language = _detect_system_language() if language == "auto" else _load_config_language()

    _current_language = language
    _translations = _load_translation_file(language)
    _loaded_app_i18n.clear()  # 重置后需重新加载插件翻译
    _install_qt_translation(language)

    if language != "zh_CN":
        logger.info("[i18n] 已加载语言: {}，共 {} 条翻译", language, len(_translations))
    return language


def tr(text: str) -> str:
    """查找翻译。

    以中文原文 text 为 key，在当前翻译表中查找对应值。
    找不到时返回原文（中文 fallback）。
    zh_CN 模式下直接返回原文，零开销。
    """
    if _current_language == "zh_CN":
        return text
    return _translations.get(text, text)


def tr_in(text: str, language: str) -> str:
    """按指定语言查词表，**不改变**当前进程语言。

    用于「已经保存但尚未重启」的提示：改语言后必须立刻用新语言告诉用户重启
    才生效，而此刻进程仍在旧语言下，``tr()`` 查的是旧表，提示语会变成用户已经
    看不懂的那一种。

    只加载核心层词表（``config/i18n/{language}.yaml`` 与 ``{language}/`` 目录），
    插件层不参与——这类提示属于软件自身文案，不属于任何插件。词表按语言缓存，
    配置内容变更仍需重启，与 ``init_i18n`` 的既有约定一致。
    """
    if language == "zh_CN":
        return text
    table = _language_tables.get(language)
    if table is None:
        table = _load_translation_file(language)
        _language_tables[language] = table
    return table.get(text, text)


def load_app_i18n(app_name: str, directory: Path | None = None) -> None:
    """加载插件的翻译文件，合并到全局翻译表。

    在 init_i18n() 之后调用，仅当语言非 zh_CN 时实际加载。词表目录优先用
    ``AppHooks.i18n_directory`` 声明的插件自带目录（外置插件不往主仓库
    ``config/i18n/apps`` 写文件）；未声明时回退到内置插件的
    ``config/i18n/apps/{app_name}`` 约定。同一插件重复调用时幂等跳过。
    """
    global _translations

    if _current_language == "zh_CN":
        return
    if app_name in _loaded_app_i18n:
        return

    app_dir = directory if directory is not None else get_config_i18n_dir() / "apps" / app_name
    if not app_dir.is_dir():
        return

    yaml_file = app_dir / f"{_current_language}.yaml"
    if not yaml_file.exists():
        return

    zh_file = app_dir / "zh_CN.yaml"

    try:
        with open(yaml_file, "r", encoding="utf-8") as f:
            data = yaml.safe_load(f) or {}
    except Exception:
        logger.exception("[i18n] 解析插件翻译文件失败: {}", yaml_file)
        return

    zh_data: dict = {}
    if zh_file.exists():
        try:
            with open(zh_file, "r", encoding="utf-8") as f:
                zh_data = yaml.safe_load(f) or {}
        except Exception:
            logger.warning("[i18n] 解析插件中文基准文件失败: {}", zh_file)

    before = len(_translations)
    _build_translation_map(zh_data, data, _translations)
    added = len(_translations) - before
    _loaded_app_i18n.add(app_name)
    if added:
        logger.info("[i18n] 已加载插件 {} 翻译: {} 条", app_name, added)


_language_loader: Callable[[], str] | None = None
_language_saver: Callable[[str], None] | None = None


def configure_language_storage(
    *,
    loader: Callable[[], str] | None = None,
    saver: Callable[[str], None] | None = None,
) -> None:
    """注入语言配置的持久化读写回调（由应用启动入口配置，避免 i18n 回引 core.config）。"""
    global _language_loader, _language_saver
    _language_loader = loader
    _language_saver = saver


def set_language(language: str) -> None:
    """切换语言（需重启生效）。

    更新持久化配置中的 language，下次启动时生效。
    """
    if _language_saver is not None:
        _language_saver(language)


def current_language() -> str:
    """返回当前语言代码。"""
    return _current_language


def tr_label(text: str) -> str:
    """表单标签：翻译后追加冒号。

    中文用全角「：」，其他语言用半角「: 」。冒号是排版符号而非翻译内容，
    不进词表；调用方写 ``QLabel(tr_label("玩法名称"))``，词表只存
    「玩法名称」一条，"+ "/「- 」等装饰前缀同理由调用方自行拼接。
    """
    suffix = "：" if _current_language == "zh_CN" else ": "
    return tr(text) + suffix


def available_languages() -> list[dict[str, str]]:
    """扫描 config/i18n/ 目录，返回可用语言列表。

    Returns:
        [{"code": "zh_CN", "name": "简体中文"}, ...]
    """
    languages = []
    if not get_config_i18n_dir().exists():
        # 发行包漏带 config/i18n 时这里只会返回简体中文，界面上没有任何异常，
        # 用户只会觉得"没有英文选项"。必须留下可行动的一行日志。
        logger.warning(
            "[i18n] 未找到 {}，界面语言只提供简体中文"
            "（发行包应随包携带 config/i18n）", get_config_i18n_dir())
        return [{"code": "zh_CN", "name": "简体中文"}]

    for yaml_file in sorted(get_config_i18n_dir().glob("*.yaml")):
        code = yaml_file.stem
        try:
            with open(yaml_file, "r", encoding="utf-8") as f:
                data = yaml.safe_load(f) or {}
            display_name = data.get("meta", {}).get("display_name", code)
            languages.append({"code": code, "name": display_name})
        except Exception:
            logger.warning("[i18n] 加载语言文件失败: {}", yaml_file)

    return languages or [{"code": "zh_CN", "name": "简体中文"}]


# ── 内部函数 ──

def _install_qt_translation(language: str) -> bool:
    """让 Qt 标准对话框按钮和提示跟随应用语言。

    应用自己的 ``tr()`` 无法覆盖 QInputDialog/QMessageBox/
    QDialogButtonBox 内部生成的标准文本；这些文本来自 Qt 的 ``qtbase``
    语言包。翻译器必须保留模块级引用，否则会被回收并立即失效。
    """
    global _qt_translator

    try:
        from PyQt6.QtCore import QCoreApplication, QLibraryInfo, QTranslator
    except ModuleNotFoundError:
        # Android/Chaquopy 使用原生界面，不随包分发 PyQt6；基础 tr() 与
        # YAML 翻译仍应可用，仅跳过桌面 Qt 标准控件的翻译器安装。
        return False

    app = QCoreApplication.instance()
    if app is None:
        return False

    if _qt_translator is not None:
        app.removeTranslator(_qt_translator)
        _qt_translator = None

    translations_dir = Path(
        QLibraryInfo.path(QLibraryInfo.LibraryPath.TranslationsPath)
    )
    candidates = [language]
    base_language = language.partition("_")[0]
    if base_language and base_language not in candidates:
        candidates.append(base_language)

    translator = QTranslator(app)
    for locale_name in candidates:
        if translator.load(str(translations_dir / f"qtbase_{locale_name}.qm")):
            app.installTranslator(translator)
            _qt_translator = translator
            return True
    logger.warning("[i18n] Qt 标准控件翻译不存在: {}", language)
    return False

def _load_translation_file(language: str) -> dict[str, str]:
    """加载指定语言的翻译，扁平化为 {原文: 译文} 字典。

    主文件 ``{language}.yaml`` 之外，还合并 ``{language}/`` 目录下的模块文件
    （按文件名排序，目录内容覆盖主文件同名段）。同时加载 zh_CN 基准
    （主文件 + ``zh_CN/`` 目录），并行递归遍历建立 中文原文 → 译文 映射；
    结构不对齐的条目自动跳过。
    """
    if language == "zh_CN":
        # 中文是原文本身，tr() 直接返回；解析基准文件只会得到空表。
        return {}
    base_dir = get_config_i18n_dir()
    yaml_file = base_dir / f"{language}.yaml"
    if not yaml_file.exists():
        logger.warning("[i18n] 翻译文件不存在: {}", yaml_file)
        return {}

    def _read(path: pathlib.Path) -> dict:
        try:
            with open(path, "r", encoding="utf-8") as f:
                return yaml.safe_load(f) or {}
        except Exception:
            logger.exception("[i18n] 解析翻译文件失败: {}", path)
            return {}

    data = _read(yaml_file)
    lang_dir = base_dir / language
    if lang_dir.is_dir():
        for module_file in sorted(lang_dir.glob("*.yaml")):
            module_data = _read(module_file)
            for key, value in module_data.items():
                if isinstance(value, dict) and isinstance(data.get(key), dict):
                    data[key].update(value)
                else:
                    data[key] = value

    # 加载中文基准文件，用于建立 原文 → 译文 映射
    zh_file = base_dir / "zh_CN.yaml"
    zh_data: dict = _read(zh_file)
    zh_dir = base_dir / "zh_CN"
    if zh_dir.is_dir():
        for module_file in sorted(zh_dir.glob("*.yaml")):
            module_data = _read(module_file)
            for key, value in module_data.items():
                if isinstance(value, dict) and isinstance(zh_data.get(key), dict):
                    zh_data[key].update(value)
                else:
                    zh_data[key] = value

    result: dict[str, str] = {}
    _build_translation_map(zh_data, data, result)
    return result


def _build_translation_map(zh_data: dict, trans_data: dict, result: dict) -> None:
    """递归遍历 zh_data 和 trans_data，建立 中文值 → 翻译值 的映射。

    两个 dict 并行递归：zh_data 取叶子值作为 key，trans_data 同路径叶子值作为 value。
    结构不对齐时（如 en_US.yaml 缺少某个节点），该分支自动跳过。
    """
    for key, trans_value in trans_data.items():
        if key == "meta":
            continue
        zh_value = zh_data.get(key) if isinstance(zh_data, dict) else None

        if isinstance(trans_value, dict) and isinstance(zh_value, dict):
            _build_translation_map(zh_value, trans_value, result)
        elif isinstance(zh_value, str) and isinstance(trans_value, str):
            result[zh_value] = trans_value
        # 结构不对齐（zh_value 为 None 或类型不匹配）→ 静默跳过


def _detect_system_language() -> str:
    """检测系统语言。"""
    try:
        from PyQt6.QtCore import QLocale
        name = QLocale.system().name()  # 如 "en_US"
        if name:
            return name
    except Exception:
        pass
    return "zh_CN"


def _load_config_language() -> str:
    """读取语言配置（未注入持久化回调时回退 zh_CN）。"""
    if _language_loader is None:
        return "zh_CN"
    try:
        return _language_loader() or "zh_CN"
    except Exception:
        return "zh_CN"
