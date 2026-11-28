"""Explicit fictional transport acceptance test. Never invokes a real login."""

import argparse
import json
import tempfile
import time
from pathlib import Path

from .controller import Controller
from .demo import create
from .storage import Store


def main():
    parser = argparse.ArgumentParser(description="虚构账号 GitHub 加密往返测试（不执行登录或抽奖）")
    parser.add_argument("--repository", required=True)
    parser.add_argument("--activity", default="LAJH1")
    args = parser.parse_args()
    directory = Path(tempfile.mkdtemp(prefix="encrypted-transport-test-"))
    source = create(directory / "fictional.xlsx")
    store = Store(directory / "test.sqlite3")
    try:
        controller = Controller(store)
        batch = controller.create(source, 1, args.repository, args.activity, simulation=True)
        print("虚构验证记录目录：", directory, flush=True)
        deadline = time.monotonic() + 3600
        while time.monotonic() < deadline:
            try:
                print(controller.sync(batch), flush=True)
                if store.db.execute("SELECT done FROM batches WHERE id=?", (batch,)).fetchone()[0]:
                    row = store.db.execute("SELECT attempt,result FROM slots WHERE batch=?", (batch,)).fetchone()
                    result = json.loads(row["result"] or "{}")
                    assert result.get("success") and row["attempt"] == 3 and result.get("draw_count") == 0
                    controller.cleanup(batch)
                    print("加密往返及两轮新 Runner 重试验证成功，临时附件已清理", flush=True)
                    return
            except RuntimeError:
                print("网络暂不可用，等待恢复", flush=True)
            time.sleep(12)
        raise RuntimeError("验证超时，保留本地记录供恢复")
    finally:
        store.close()


if __name__ == "__main__":
    main()
