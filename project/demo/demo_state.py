"""공유 설정·상태 — demo_inference.py / demo_load.py / demo_api.py / demo_server.py가 공통으로 쓴다.

sys.path 부트스트랩과 collect_metrics dual-import(저장소/Pi 번들 양쪽 대응)를 여기서 한 번만 하고,
나머지 모듈은 이 모듈에서 필요한 이름을 가져다 쓴다. `_state`/`_load_state`/`_load_timers`처럼
언더스코어가 붙은 것들은 모듈 간 공유되는 가변 상태다 — 재할당(rebind)이 필요한 쪽(주로
demo_inference.py의 `_state`)은 `import demo_state`로 모듈 자체를 들고 `demo_state._state = ...`
식으로 접근해야 다른 모듈에서도 새 값이 보인다. `from demo_state import _state`로 이름만
가져오면 그 모듈 안에서의 재할당이 공유되지 않는다.
"""
from __future__ import annotations

import argparse
import json
import os
import queue
import sys
import threading
from pathlib import Path

HERE = Path(__file__).resolve().parent
PROJECT_ROOT = HERE.parent
REPO_ROOT = PROJECT_ROOT.parent
sys.path.insert(0, str(PROJECT_ROOT))
sys.path.insert(0, str(PROJECT_ROOT / "scripts"))
sys.path.insert(0, str(HERE))  # Pi 번들: collect_metrics.py 가 옆에 있음

# 대역 선택(2026-10-05): collect_metrics가 import 시점에 AP_INTERFACE를 읽으므로 import 전에 --band를 먼저 본다.
#   24g(기본) = wlan0 + 2.4GHz 24세션 모델·캐노니컬 스케일러 / 5g = wlan1 + 5GHz 혼합(80+40MHz) 모델·5GHz 전용 스케일러.
_pre = argparse.ArgumentParser(add_help=False); _pre.add_argument("--band", choices=("24g", "5g"), default=os.environ.get("DEMO_BAND", "24g"))
_pre.add_argument("--mt6000", action="store_true")
_pa = _pre.parse_known_args()[0]
BAND, MT6000 = _pa.band, _pa.mt6000
# 2026-10-20 --mt6000: 순정 OpenWrt MT6000(2.4GHz phy0-ap0) — 원인 3분류·전환 명령 후보(cause_advisor.py)가 켜진다.
os.environ.setdefault("AP_INTERFACE", "phy0-ap0" if MT6000 else ("wlan1" if BAND == "5g" else "wlan0"))

# 저장소에서 실행하면 scripts.collect_metrics, Pi 번들에서 실행하면 collect_metrics.
try:
    from scripts.collect_metrics import (  # noqa: E402
        APPoller, MOVING_AVG_WINDOW, SSH_CMD, calculate_channel_occupancy,
        calculate_station_deltas, parse_ap_cycle, summarize_stations,
    )
except ImportError:
    from collect_metrics import (  # noqa: E402
        APPoller, MOVING_AVG_WINDOW, SSH_CMD, calculate_channel_occupancy,
        calculate_station_deltas, parse_ap_cycle, summarize_stations,
    )

# ---------------------------------------------------------------- static config
FEATURES = (
    "throughput_mbps", "channel_occupancy_percent", "tx_retry_ratio",
    "rssi_dbm", "rssi_delta_db", "rssi_moving_avg_dbm", "sta_tx_bitrate_mean",
)
WINDOW = 12  # matches utils.ap_features.WINDOW_SIZE + the [1,12,7] ONNX (10->12, 2026-09-01).
CONFIRM = 5                              # 라벨 히스테리시스 (표시/제어용 후처리, 모델·평가엔 없음)
LABELS = ["정상", "경고", "혼잡", "심각"]
ALLOWED_RATES = {"10M", "20M", "30M", "40M", "off"}
ALLOWED_PACKET_SIZES = {1400, 200}       # -l 값. 1400=일반(기본), 200=소패킷(같은 bitrate라도
                                          # 초당 패킷 수가 많아 occupancy·retry가 더 크게 뜸 —
                                          # 16차 데이터 수집(smallpkt_*)에서 검증된 축.
DEFAULT_PACKET_SIZE = 1400
LOAD_DURATION_S = 10                     # 부하 버튼 클릭 시 자동 종료까지 걸리는 시간
PHONE_MAC_PREFIX = {"s21": "06:0f", "s26": "ca:79"}  # dhcp.leases 기준

MODEL_NAME = "ap_early_exit_fixed_unified_int8_v2.onnx"


def _resolve(repo_path: Path, bundle_name: str) -> Path:
    """저장소 경로가 있으면 그걸, 없으면 스크립트 옆(Pi 번들)을 쓴다."""
    return repo_path if repo_path.exists() else (HERE / bundle_name)


def parse_args() -> argparse.Namespace:
    p = argparse.ArgumentParser(description=__doc__,
                                formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--host", default=os.environ.get("DEMO_HOST", "0.0.0.0"))
    p.add_argument("--port", type=int, default=int(os.environ.get("DEMO_PORT", "8000")))
    p.add_argument("--iperf-target", default=os.environ.get("DEMO_IPERF_TARGET", "192.168.8.226"),
                   help="폰들이 iperf3 UDP 를 쏠 대상 IP. 노트북 실행 시 노트북 wifi IP, "
                        "파이 실행 시 파이 자신의 192.168.8.x IP.")
    p.add_argument("--s21", default=os.environ.get("DEMO_S21", "s21"),
                   help="S21 폰 SSH 대상 (host 별칭 또는 user@ip). 노트북은 ~/.ssh/config 별칭, "
                        "파이는 user@192.168.8.x 로.")
    p.add_argument("--s26", default=os.environ.get("DEMO_S26", "s26"))
    p.add_argument("--s21-port", type=int, default=5201, help="S21 부하용 iperf3 -s 포트")
    p.add_argument("--s26-port", type=int, default=5202, help="S26 부하용 iperf3 -s 포트")
    p.add_argument("--band", choices=("24g", "5g"), default=BAND,
                   help="24g=2.4GHz(wlan0, 24세션 모델) | 5g=5GHz(wlan1, 80+40MHz 혼합 모델·5GHz 스케일러). 환경변수 DEMO_BAND도 가능")
    if MT6000:   # 2026-10-18 MT6000 배포 모델(m1~m14) — 점유율에 AP 송신이 포함돼 Opal 모델·스케일러와 섞지 않는다
        mk = PROJECT_ROOT / "checkpoints" / "ap_v2_mt6k_20261018" / "selected"   # Pi 번들에선 옆의 mt6k/ 폴더
        dm, ds = _resolve(mk / MODEL_NAME, "mt6k/" + MODEL_NAME), _resolve(mk / "scaler_params.json", "mt6k/scaler_params.json")
    elif BAND == "5g":   # 2026-10-05 5GHz 시연 모델. Pi 번들에선 옆의 5g/ 폴더
        dm = _resolve(PROJECT_ROOT / "checkpoints" / "ap_v2_5g_mixed_20261005" / "selected" / MODEL_NAME, "5g/" + MODEL_NAME)
        ds = _resolve(PROJECT_ROOT / "checkpoints" / "ap_v2_5g_mixed_20261005" / "selected" / "scaler_params.json", "5g/scaler_params.json")
    else:
        dm = _resolve(PROJECT_ROOT / "checkpoints" / "ap_v2_redesign2_24sess_20260928" / "selected" / MODEL_NAME,  # 2026-09-28 24세션
                      MODEL_NAME)
        ds = _resolve(PROJECT_ROOT / "data" / "ap_metrics_v2_redesign2" / "scaler_params.json", "scaler_params.json")
    p.add_argument("--mt6000", action="store_true", default=MT6000,
                   help="MT6000(2.4GHz, phy0-ap0, MT6000 모델) + 원인 3분류·전환 명령 후보 표시")
    p.add_argument("--apply-switch", action="store_true",
                   help="--mt6000: 전환 권고가 나면 실제로 CSA 전환 (기본은 명령 후보만 표시)")
    p.add_argument("--gen-cooldown", type=float, default=600, help="--mt6000: 전환 후보 실측 뒤 다시 안 돌리는 초")
    p.add_argument("--find-verify", type=int, default=0,
                   help="--mt6000: '찾기'에서 상위 후보 N개 채널로 실제로 옮겨 가 재 봄 (12-02부터 기본 0 = 스캔만 — 옮겨 다니는 동안 "
                        "노트북·폰 연결이 끊겼음. 연구용 정확도가 필요하면 2)")
    p.add_argument("--find-gap", type=float, default=4,
                   help="'찾기' 스캔 2회 사이 간격 초 (12-02: 15 → 4, 연달아 3번 스캔하면 노트북이 끊긴 적 있어 0은 피함)")
    p.add_argument("--find-air", type=float, default=4,
                   help="'찾기'에서 지금 채널 점유율을 재는 초 (12-02: 10 → 4)")
    p.add_argument("--auto-find", action="store_true",
                   help="--mt6000: 전환 알림(외부 간섭)이 나면 후보 채널 실측을 자동 시작 (12-02부터 기본 꺼짐 — 실측이 공유기를 "
                        "후보 채널로 잠깐씩 옮겨서 노트북·폰 연결이 끊겼음. 기본은 화면 '더 나은 채널 찾기' 버튼으로만)")
    p.add_argument("--apply-steer", action="store_true",
                   help="--mt6000: 원인이 우리 부하면 2.4GHz에서 가장 많이 쓰는 기기를 실제로 5GHz로 옮김 (기본은 후보만 표시)")
    p.add_argument("--steer-keep", nargs="*", default=[], help="--mt6000: 5GHz로 옮기면 안 되는 기기 MAC")
    p.add_argument("--model", type=Path, default=dm)
    p.add_argument("--scaler", type=Path, default=ds)
    p.add_argument("--confirm", type=int, default=CONFIRM)
    p.add_argument("--no-iperf-server", action="store_true",
                   help="iperf3 -s 자동 기동 안 함 (대상 호스트에서 이미 돌고 있을 때)")
    p.add_argument("--replay", type=Path, nargs="+", default=None,
                   help="AP 대신 수집된 세션 CSV를 순서대로 반복 재생 (2026-10-01, AP 없이 화면 시연·점검용). "
                        "부하 버튼은 실제 폰에만 작동하므로 재생 중엔 그래프에 영향 없음.")
    p.add_argument("--replay-interval", type=float, default=1.0, help="재생 시 한 행당 초 (기본 1.0)")
    p.add_argument("--min-interval", type=float, default=1.0,
                   help="실시간 폴링 최소 간격 초 (12-02: MT6000 busybox는 'sleep 0.5'를 거부해 원격 루프가 0.2초로 돌았음 — "
                        "학습 데이터 간격 약 1초에 맞춤)")
    return p.parse_args()


ARGS = parse_args()
PHONES = {
    "s21": {"ssh": ARGS.s21, "port": ARGS.s21_port},
    "s26": {"ssh": ARGS.s26, "port": ARGS.s26_port},
}

# ---------------------------------------------------------------- shared state
_lock = threading.Lock()
_state: dict = {"ready": False, "msg": "시작 중..."}
_clients: list[queue.Queue] = []
# 10-22 화면 버튼(채널 찾기·전환 / 5GHz 유도): 실시간 MT6000 루프가 {"runner", "steer"}를 넣는다. 재생 모드면 None.
_actions: dict | None = None
_load_state: dict = {
    "s21": {"rate": "off", "packet_size": DEFAULT_PACKET_SIZE},
    "s26": {"rate": "off", "packet_size": DEFAULT_PACKET_SIZE},
}
_load_timers: dict[str, threading.Timer] = {}


def _broadcast(obj: dict) -> None:
    data = f"data: {json.dumps(obj, ensure_ascii=False)}\n\n".encode("utf-8")
    with _lock:
        dead = []
        for q in _clients:
            try:
                q.put_nowait(data)
            except queue.Full:
                dead.append(q)
        for q in dead:
            _clients.remove(q)
