"""Provide the logger for offline CI when AstrBot is absent."""

import sys
from importlib.util import find_spec
from types import ModuleType
from unittest.mock import Mock

if find_spec("astrbot") is None:
    api = ModuleType("astrbot.api")
    api.logger = Mock()
    sys.modules["astrbot"] = ModuleType("astrbot")
    sys.modules["astrbot.api"] = api
