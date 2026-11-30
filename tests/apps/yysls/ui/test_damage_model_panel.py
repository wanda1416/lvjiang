"""伤害建模页：顶部「流派」那行只放一个下拉框和一行来源标签，只能是它自己的高度。

QSplitter 的垂直 sizePolicy 是 Preferred，自己不会去要窗口多出来的高度。
少了纵向 stretch 时，那部分高度会整块摊到上面那行 QHBoxLayout 上（行里的
QLabel 垂直策略是默认的 Preferred，能被无限拉高），实测把 22px 的行拉成
266px，下拉框孤零零地飘在中间。这条用例钉住「剩余高度归 splitter」。
"""

from PyQt6.QtWidgets import QApplication, QVBoxLayout, QWidget

from lvjiang.apps.yysls.ui.game_settings.damage_model_panel import DamageModelPanel


def test_school_row_keeps_its_natural_height(qtbot):
    host = QWidget()
    layout = QVBoxLayout(host)
    panel = DamageModelPanel()
    layout.addWidget(panel)
    qtbot.addWidget(host)
    host.resize(1184, 784)
    host.show()
    QApplication.processEvents()

    panel_layout = panel.layout()
    assert panel_layout is not None
    row = panel_layout.itemAt(0)
    splitter = panel_layout.itemAt(1)

    # 顶部那行保持自己的高度，不被富余高度撑开。
    assert row.geometry().height() <= row.sizeHint().height() + 4
    # 富余高度落到 splitter 上，表格区跟着窗口变高。
    assert splitter.geometry().height() > splitter.sizeHint().height() + 100
