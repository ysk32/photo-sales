"""pytest用。手元の環境変数に関係なく、開発用の設定で動かす。"""

import os

os.environ["PS_DEBUG"] = "1"

from .settings import *  # noqa: E402, F403
