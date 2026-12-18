"""Per-game rt-upscaler options, staged until the game editor saves."""

from PyQt6.QtCore import Qt
from PyQt6.QtGui import QIntValidator
from PyQt6.QtWidgets import QFrame, QGridLayout, QHBoxLayout, QLabel, QLineEdit, QPushButton, QVBoxLayout

from .. import tooltips as tips
from ..combos import NAGOComboBox
from ..game_settings import crop_value
from ..gog import _parse_upscale_crop
from ..widgets_base import _NAGODialog


# In rt-upscaler's quality order. "none" still scales the window.
MODELS = {
    "none": "none — no AI model, scaler only",
    "veryfast": "veryfast — fastest, lowest quality",
    "faster": "faster",
    "fast": "fast — default",
    "3x12": "3x12",
    "4x12": "4x12",
    "4x16": "4x16",
    "4x24": "4x24",
    "4x32": "4x32",
    "8x32": "8x32 — highest quality, slowest",
}


class UpscaleDialog(_NAGODialog):
    def __init__(self, parent, model, crop):
        super().__init__(parent)
        self.setWindowTitle("rt-upscaler")
        self.setWindowFlags(Qt.WindowType.Dialog | Qt.WindowType.FramelessWindowHint)
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground)
        self.setMinimumWidth(420 + 2 * self._SHADOW)
        outer = QVBoxLayout(self)
        outer.setContentsMargins(*([self._SHADOW] * 4))
        panel = QFrame()
        panel.setObjectName("dialogRoot")
        outer.addWidget(panel)
        layout = QVBoxLayout(panel)
        layout.setContentsMargins(22, 20, 22, 20)
        layout.setSpacing(12)
        title = QLabel(self.windowTitle())
        title.setObjectName("dlgTitle")
        layout.addWidget(title)

        self.model = NAGOComboBox()
        self.model.setObjectName("dlgCombo")
        self.model.setToolTip(tips.UPSCALE_MODEL)
        for key, text in MODELS.items():
            self.model.addItem(text, key)
        self.model.setAccessibleName("Upscaling model")
        self.model.setMinimumHeight(36)
        layout.addWidget(QLabel("Upscaling model"))
        layout.addWidget(self.model)
        layout.addSpacing(5)
        layout.addWidget(QLabel("Crop edges (pixels)"))
        grid = QGridLayout()
        grid.setSpacing(10)
        self.fields = []
        # Wine captures menu bars inside the X11 window. Preserve the crop
        # order expected by the launch command, including zero-valued edges.
        for i, side in enumerate(("top", "bottom", "left", "right")):
            field = QLineEdit()
            field.setObjectName("dlgInput")
            field.setAlignment(Qt.AlignmentFlag.AlignCenter)
            field.setValidator(QIntValidator(0, 9999, field))
            field.setMinimumHeight(36)
            field.setToolTip(tips.upscale_crop(side))
            field.setAccessibleName(side.title())
            label = QLabel(side.title())
            label.setBuddy(field)
            row, col = divmod(i, 2)
            grid.addWidget(label, row, col * 2)
            grid.addWidget(field, row, col * 2 + 1)
            self.fields.append(field)
        layout.addLayout(grid)
        layout.addSpacing(8)
        actions = QHBoxLayout()
        self.reset = QPushButton("Reset")
        self.cancel = QPushButton("Cancel")
        self.apply = QPushButton("Apply")
        for button in (self.reset, self.cancel, self.apply):
            button.setObjectName("primary" if button is self.apply else "secondary")
            button.setAutoDefault(False)
            actions.addWidget(button)
            if button is self.reset:
                actions.addStretch()
        layout.addLayout(actions)
        self.apply.setDefault(True)
        self.reset.clicked.connect(lambda: self._load("fast", ""))
        self.cancel.clicked.connect(self.reject)
        self.apply.clicked.connect(self.accept)
        self._load(model, crop)

    def _load(self, model, crop):
        self.model.setCurrentIndex(self.model.findData(model))
        for field, value in zip(self.fields, _parse_upscale_crop(crop)):
            field.setText(str(value))

    def values(self):
        return self.model.currentData(), crop_value(field.text() for field in self.fields)
