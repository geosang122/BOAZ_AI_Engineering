"""raw → clean → mart. 예: uv run python scripts/transform.py 20261118_qwen_toolcall_113006"""

import argparse
from pathlib import Path

from dotenv import load_dotenv

from storage.backend import Store
from storage.publication_status import follow_publication
from storage.run_publication import RunNotReady, publish_search_timeouts
from storage.transform import clean_to_mart, raw_to_clean


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("run_id")
    parser.add_argument(
        "--publish-search-timeouts",
        type=Path,
        metavar="STATE_DIR",
        help="생산자 목록과 원본을 대조해 검색 시간 초과 결과 파일을 공개한다",
    )
    parser.add_argument(
        "--wait-for-spans",
        type=int,
        metavar="SECONDS",
        help="기대 목록 확정 후 이 시간까지만 원본을 기다리며 Grafana 상태를 기록한다",
    )
    args = parser.parse_args()
    load_dotenv(Path(__file__).resolve().parents[1] / ".env")
    if args.wait_for_spans is not None:
        if args.publish_search_timeouts is None or args.wait_for_spans < 1:
            parser.error("--wait-for-spans에는 양의 초와 --publish-search-timeouts가 필요하다")
        try:
            status = follow_publication(
                args.run_id, Store, args.publish_search_timeouts, args.wait_for_spans
            )
        except RunNotReady as exc:
            parser.exit(1, f"{exc}\n")
        print(status["state"])
        if status["state"] != "ready":
            parser.exit(1)
        return
    store = Store()
    if args.publish_search_timeouts is not None:
        try:
            print(publish_search_timeouts(args.run_id, store, args.publish_search_timeouts))
        except RunNotReady as exc:
            parser.exit(1, f"{exc}\n")
        return
    raw_to_clean(args.run_id, store)
    clean_to_mart(args.run_id, store)


if __name__ == "__main__":
    main()
