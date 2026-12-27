"""Wine and Proton preferences, prefix location and the global environment grid."""

from pathlib import Path

from PyQt6.QtCore import QEvent, QPoint, Qt, QTimer
from PyQt6.QtWidgets import (
    QApplication, QFileDialog, QFrame, QHBoxLayout, QLabel, QLineEdit, QPushButton, QScrollArea,
    QSizePolicy, QVBoxLayout, QWidget,
)

from ..config import get_setting
from ..common import PREFIXES_PATH
from ..icons import ph_icon
from ..prefix import NAGO_MANAGED_ENV, parse_env_lines
from ..combos import NAGOComboBox, ProtonComboBox
from .. import tooltips as tips


class WineSettings:
    def _build_wine_controls(self):
        self.proton_selector = ProtonComboBox(get_setting("default_proton", self.config), horizontal=False, config=self.config)
        self.proton_selector.hint_lbl.hide()
        self.prefix_path_input = QLineEdit(get_setting("prefixes_path", self.config))
        self.prefix_path_input.setObjectName("dlgInput")
        self.prefix_path_input.setPlaceholderText(str(PREFIXES_PATH))
        self._pg_shader_cache_chk = self._setting_switch("per_game_shader_cache", "Per-game shader cache")
        self._protonfixes_chk = self._setting_switch("protonfixes", "Protonfixes")
        # Program scaling: one rule for Run in prefix, installers and Utilities
        # (never games). Saved with Save. See wine_reg._scale_dpi.
        self._scale_combo = NAGOComboBox()
        self._scale_combo.setObjectName("dlgCombo")
        for _lbl, _val in (("Match display", "auto"), ("125%", "120"), ("150%", "144"),
                           ("175%", "168"), ("200%", "192"), ("Off", "off")):
            self._scale_combo.addItem(_lbl, userData=_val)
        self._scale_combo.setFixedWidth(160)
        self._scale_combo.setToolTip(tips.PREFIX_SCALE)
        self._set_scale_combo(self.config)

        self._build_env_grid()

    def _build_env_grid(self):
        self._global_env_grid = QWidget()
        self._global_env_grid.setObjectName("envGrid")
        self._global_env_grid.setAttribute(Qt.WidgetAttribute.WA_StyledBackground, True)
        self._global_env_grid.setSizePolicy(QSizePolicy.Policy.Preferred, QSizePolicy.Policy.Expanding)
        grid_outer = QVBoxLayout(self._global_env_grid)
        grid_outer.setContentsMargins(0, 0, 0, 0)
        grid_outer.setSpacing(0)
        hdr_frame = QFrame()
        hdr_frame.setObjectName("envGridHeader")
        hdr_layout = QHBoxLayout(hdr_frame)
        hdr_layout.setContentsMargins(2, 0, 0, 2)
        hdr_layout.setSpacing(8)
        self._env_hdr_key = QLabel("Variable")
        self._env_hdr_key.setObjectName("envHdrKey")
        self._env_hdr_val = QLabel("Value")
        self._env_hdr_val.setObjectName("envHdrVal")
        hdr_key = self._env_hdr_key
        hdr_val = self._env_hdr_val
        # 13:7 matches _add_env_row's field stretches exactly — the old 3:1
        # put the "Value" header at 75% width while value fields start at 65%,
        # drifting further apart the wider the window.
        hdr_layout.addWidget(hdr_key, 13)
        hdr_layout.addWidget(hdr_val, 7)
        hdr_layout.addSpacing(28)
        grid_outer.addWidget(hdr_frame)
        self._env_rows_widget = QWidget()
        self._env_rows_layout = QVBoxLayout(self._env_rows_widget)
        self._env_rows_layout.setContentsMargins(0, 6, 0, 6)
        self._env_rows_layout.setSpacing(0)
        self._env_rows_layout.setAlignment(Qt.AlignmentFlag.AlignTop)
        # Add variable: a + in the trash buttons' column, on the row right
        # after the last variable (_add_env_row inserts above it). As tall as
        # a variable row (v2_fit_env), so the list stays whole rows.
        self._env_add_row = QWidget()
        _ah = QHBoxLayout(self._env_add_row)
        _ah.setContentsMargins(0, 3, 0, 3)
        _ah.addStretch(1)
        self._env_add_btn = QPushButton()
        self._env_add_btn.setIcon(ph_icon("plus", 22))
        self._env_add_btn.setObjectName("envAddBtn")
        self._env_add_btn.setFixedSize(28, 28)
        self._env_add_btn.setToolTip(tips.ADD_VAR)
        self._env_add_btn.clicked.connect(self._on_env_add)
        _ah.addWidget(self._env_add_btn)
        self._env_rows_layout.addWidget(self._env_add_row)
        env_scroll = self._v2_env_scroll = QScrollArea()
        env_scroll.setWidgetResizable(True)
        env_scroll.setWidget(self._env_rows_widget)
        env_scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        env_scroll.setMinimumHeight(120)
        env_scroll.setSizePolicy(QSizePolicy.Policy.Preferred, QSizePolicy.Policy.Expanding)
        env_scroll.setFrameShape(QFrame.Shape.NoFrame)
        grid_outer.addWidget(env_scroll, 1)
        self._reset_env_rows(self.config)

    def _reset_env_rows(self, cfg):
        for i in reversed(range(self._env_rows_layout.count())):
            w = self._env_rows_layout.itemAt(i).widget()
            if w is not None and w is not self._env_add_row:
                self._env_rows_layout.removeWidget(w)
                w.hide()
                w.deleteLater()
        pairs = list(parse_env_lines(get_setting("global_env", cfg)).items())
        if not pairs:
            pairs = [("", "")]
        for k, v in pairs:
            self._add_env_row(k, v)

    ENV_ROWS_VISIBLE = 4

    def v2_fit_env(self, rows: int | None = None) -> int:
        """Size the env list to show exactly `rows` (default ENV_ROWS_VISIBLE) whole rows —
        never a half row cut by the box edge. Measured from a real row (or a
        styled probe field when the list is empty), so it holds at any font
        or scale; call once the page is polished."""
        sc = getattr(self, "_v2_env_scroll", None)
        if sc is None:
            return 0
        rows = rows or self.ENV_ROWS_VISIBLE
        row = None
        for i in range(self._env_rows_layout.count()):
            row = self._env_rows_layout.itemAt(i).widget()
            if row is not None and row is not getattr(self, "_env_add_row", None):
                break
            row = None
        if row is not None:
            pitch = row.sizeHint().height()
        else:
            probe = QLineEdit()
            probe.setObjectName("dlgInputMono")
            probe.ensurePolished()
            pitch = max(probe.sizeHint().height(), 28) + 6   # row margins 3+3
            probe.deleteLater()
        # The 6 px breathing room above and below the rows lives OUTSIDE the
        # scrolled content (viewport margins), not inside it. Inside, the
        # content was "margin + k rows + margin" while the view was N rows
        # plus some margin — the two could never both be whole rows, so either
        # exactly-N showed a scrollbar or the top of row N+1 peeked in. Now the
        # view is exactly N rows and the content exactly k rows: no scrollbar
        # at k == N, and both ends of the scroll land on row edges.
        if not getattr(self, "_env_vp_margins_moved", False):
            m = self._env_rows_layout.contentsMargins()
            self._env_vp_pad = (m.top(), m.bottom())
            self._env_rows_layout.setContentsMargins(m.left(), 0, m.right(), 0)
            sc.setViewportMargins(0, m.top(), 0, m.bottom())
            self._env_vp_margins_moved = True
        top, bot = self._env_vp_pad
        sc.setFixedHeight(top + bot + pitch * rows + sc.frameWidth() * 2)
        sc.verticalScrollBar().setSingleStep(pitch)
        if getattr(self, "_env_add_row", None) is not None:
            self._env_add_row.setFixedHeight(pitch)
        # Qt only re-measures layouts of visible widgets. When Wine & Proton
        # isn't the current tab (Settings opens on General), its page keeps a
        # cached sizeHint from whatever height the list had last time it was
        # shown — the dialog then gets sized from a stale number and the tab
        # scrolls. Drop the cached hints up the chain so the measurement is live.
        w = sc.parentWidget()
        while w is not None:
            w.updateGeometry()
            if w.layout() is not None:
                w.layout().invalidate()
            if w is self:
                break
            w = w.parentWidget()
        QApplication.sendPostedEvents(None, QEvent.Type.LayoutRequest.value)
        return pitch


    def _add_env_row(self, key: str = "", value: str = ""):
        """Add one KEY / VALUE row to the global env grid."""
        row_widget = QWidget()
        row_widget.setObjectName("envGridRow")
        rl = QHBoxLayout(row_widget)
        rl.setContentsMargins(0, 3, 0, 3)
        rl.setSpacing(8)
        key_input = QLineEdit(key)
        key_input.setObjectName("dlgInputMono")
        key_input.setPlaceholderText("KEY")
        val_input = QLineEdit(value)
        val_input.setObjectName("dlgInputMono")
        val_input.setPlaceholderText("value")
        del_btn = QPushButton()
        del_btn.setIcon(ph_icon("trash-simple", 22))
        del_btn.setObjectName("envDelBtn")
        del_btn.setFixedWidth(28)
        del_btn.setFixedHeight(28)
        del_btn.setToolTip(tips.REMOVE_VAR)
        del_btn.clicked.connect(lambda: self._remove_env_row(row_widget))
        # Flag managed keys while typing because launch preparation ignores them.
        def _validate_key(_txt=None, _inp=key_input):
            bad = _inp.text().strip().upper() in NAGO_MANAGED_ENV
            _inp.setProperty("envKeyBad", bad)
            _inp.setToolTip(
                tips.ENV_MANAGED if bad else "")
            _st = _inp.style()
            _st.unpolish(_inp)
            _st.polish(_inp)
        key_input.textChanged.connect(_validate_key)
        _validate_key()
        rl.addWidget(key_input, 13)
        rl.addWidget(val_input, 7)
        rl.addWidget(del_btn)
        # Keep explicit references. Qt's recursive findChildren order can change when a
        # row gains another field.
        row_widget._key_input = key_input
        row_widget._val_input = val_input
        _at = self._env_rows_layout.indexOf(self._env_add_row)
        if _at >= 0:
            self._env_rows_layout.insertWidget(_at, row_widget)
        else:
            self._env_rows_layout.addWidget(row_widget)

    def _place_env_sb(self):
        """Put the env list's scrollbar in the section's right padding, level
        with the list; shown only while the list scrolls and is on screen."""
        sb = getattr(self, "_env_ext_sb", None)
        sc = getattr(self, "_v2_env_scroll", None)
        pane = getattr(self, "_env_sb_pane", None)
        if sb is None or sc is None or pane is None:
            return
        src = sc.verticalScrollBar()
        sb.setPageStep(src.pageStep())
        sb.setSingleStep(src.singleStep())
        on = src.maximum() > 0 and sc.isVisible()
        if on:
            w = 6                           # the stylesheet's scrollbar width
            tl = sc.mapTo(pane, QPoint(0, 0))
            right = tl.x() + sc.width()
            x = right + max(0, (pane.width() - right - w) // 2)
            top, bot = getattr(self, "_env_vp_pad", (0, 0))
            sb.setGeometry(x, tl.y() + top, w, max(0, sc.height() - top - bot))
            sb.raise_()
        sb.setVisible(on)

    def _on_env_add(self):
        """+ : a new empty row, scrolled into view with the + under it, and
        its KEY field focused."""
        self._add_env_row("", "")
        sc = getattr(self, "_v2_env_scroll", None)
        _at = self._env_rows_layout.indexOf(self._env_add_row)
        new = self._env_rows_layout.itemAt(_at - 1).widget() if _at > 0 else None

        if sc is not None:
            # The list's height (and scroll range) only updates once the
            # layout has run: scroll to the end when the range grows.
            sb = sc.verticalScrollBar()

            def _to_end(_lo=0, hi=None, sb=sb):
                try:
                    sb.rangeChanged.disconnect(_to_end)
                except TypeError:
                    pass                # already done
                sb.setValue(sb.maximum() if hi is None else hi)
            sb.rangeChanged.connect(_to_end)
            # Also once the layout pass is surely over: if the range didn't
            # change (the list still fits), this just unhooks the handler.
            QTimer.singleShot(50, _to_end)
        if new is not None and getattr(new, "_key_input", None) is not None:
            new._key_input.setFocus()

    def _remove_env_row(self, row_widget: QWidget):
        # Hide first: deleteLater() only runs on the next event-loop pass, and
        # until then the detached row keeps painting at its old spot, under
        # the rows the layout slides up into it.
        self._env_rows_layout.removeWidget(row_widget)
        row_widget.hide()
        row_widget.deleteLater()

    def _collect_global_env(self) -> str:
        """Collect all KEY=VALUE rows from the grid into a newline-separated string."""
        lines = []
        for i in range(self._env_rows_layout.count()):
            w = self._env_rows_layout.itemAt(i).widget()
            if w is None:
                continue
            # Read the fields by their explicit tags (set in _add_env_row), not
            # by findChildren() position. getattr guards against a row widget
            # that somehow isn't one of ours.
            key_input = getattr(w, "_key_input", None)
            val_input = getattr(w, "_val_input", None)
            if key_input is None or val_input is None:
                continue
            k = key_input.text().strip()
            v = val_input.text().strip()
            if k:
                lines.append(f"{k}={v}")
        return "\n".join(lines)

    def _set_scale_combo(self, cfg: dict):
        i = self._scale_combo.findData(str(get_setting("prefix_scale", cfg)))
        self._scale_combo.setCurrentIndex(i if i != -1 else 0)

    def _browse_prefix_path(self):
        start = self.prefix_path_input.text().strip() or str(Path.home())
        path = QFileDialog.getExistingDirectory(self, "Select Prefixes Folder", start)
        if path:
            self.prefix_path_input.setText(path)
