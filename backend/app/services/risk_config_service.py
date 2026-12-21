import json
import os

from pathlib import Path

from app.core import runtime

CONFIG_FILE = Path("config/risk_config.json")


class RiskConfigService:

    @staticmethod
    def load():

        if not os.path.exists(CONFIG_FILE):
            RiskConfigService.save(
                runtime.GLOBAL_RISK
            )

            return

        with open(
            CONFIG_FILE,
            "r",
            encoding="utf-8"
        ) as f:

            data = json.load(f)

        runtime.GLOBAL_RISK.update(data)

    @staticmethod
    def save(data):
        # 父目录可能不存在（新机器/容器首启）：risk_config.json 被 .gitignore 忽略不入库，
        # 写前建目录，与 combo.py 的 CONFIG_FILE.parent.mkdir 同口径
        CONFIG_FILE.parent.mkdir(parents=True, exist_ok=True)
        with open(
            CONFIG_FILE,
            "w",
            encoding="utf-8"
        ) as f:

            json.dump(
                data,
                f,
                indent=4,
                ensure_ascii=False
            )