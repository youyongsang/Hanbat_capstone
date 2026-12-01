"""실시간 AP 혼잡 감지 — 최소 라이브 추론 루프.

실제 AP(GL.iNet Opal)에서 `iw` 텔레메트리를 지속 폴링 → 7-feature 계산 →
window 10 → min-max 정규화(scaler_params.json) → ONNX(unified INT8) 추론 →
혼잡 라벨을 1초 간격으로 터미널에 출력한다.

"스파이크가 아닌 현 상태"를 잡기 위한 4겹 안정화:
  1) LSTM window 10 (~10~20초 이력) — 1폴링 튐은 창을 거의 안 움직임 (주 메커니즘, 학습과 동일)
  2) occupancy = 최근 3폴링 median   (collect_metrics.py와 동일)
  3) tx_retry_ratio = 최근 5폴링 rolling 비율
  4) rssi_moving_avg = 최근 5폴링 평균
  + 라벨 히스테리시스: 원시 예측이 K회 연속 일치해야 '확정 라벨'이 바뀜 (--confirm)
  + 채널 전환 판단(2026-10-01, switch_advisor.py): 화면 표시와 별개로 원시 예측에서 "최근 3폴링 중 2번 심각"이면
    전환 필요 알림 1회 + 명령 후보(실행 안 함), 30폴링 동안 심각이 없어야 다음 알림. 점유율은 낮은데 처리량이
    높으면 "다운링크 우세 — 판정 불확실" 표시. 알림은 --event-log(JSONL)로도 남긴다.
  + 원인·전환 명령 후보(2026-10-20, cause_advisor.py, MT6000 전용 --mt6000): 경고 이상이면 원인 3분류(약한 기기 /
    이웃 간섭 / 우리 부하)와 조치를 줄 끝에 표시. 전환 알림이 났는데 원인이 이웃 간섭이면 channel_candidates.py를
    백그라운드로 돌려 후보 채널을 실측 확인(약 90초)하고 전환 명령 후보를 낸다. 원인이 다르면 전환 대신 그 원인의 조치.
    실제 전환은 --apply-switch일 때만.
  + 5GHz 유도(2026-10-22, band_steer.py): 전환 알림이 났는데 원인이 우리 부하면 2.4GHz에서 가장 많이 쓰는 기기를 골라
    같은 공유기의 5GHz로 옮긴다(802.11v BTM → 안 되면 내보내기 + 2.4GHz 재접속 잠시 금지). 실제 이동은 --apply-steer일 때만.

feature 계산은 collect_metrics.py의 헬퍼를 그대로 재사용해 학습 시점과 동일하게 맞춘다.
victim 프로브(라벨링 전용)는 없음 — 추론엔 불필요.

사용:
  python project/scripts/live_congestion.py
  python project/scripts/live_congestion.py --model <onnx> --confirm 3
  python project/scripts/live_congestion.py --mt6000 --raw      # MT6000: 전용 모델·phy0-ap0·원인·전환 후보
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import time
from collections import deque
from pathlib import Path
from statistics import median

import numpy as np
import onnxruntime as ort

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))
sys.path.insert(0, str(Path(__file__).resolve().parent))  # bundle dir (collect_metrics.py 옆)

# --mt6000 (2026-10-20): collect_metrics가 import 시점에 AP_INTERFACE를 읽으므로 import 전에 본다.
MT6000 = "--mt6000" in sys.argv
if MT6000:
    os.environ.setdefault("AP_INTERFACE", "phy0-ap0")

# 저장소에서 실행하면 scripts.collect_metrics, Pi 번들에서 실행하면 collect_metrics.
try:
    from scripts.collect_metrics import (  # noqa: E402
        APPoller, MOVING_AVG_WINDOW, calculate_channel_occupancy,
        calculate_station_deltas, parse_ap_cycle, summarize_stations, summarize_link_efficiency, summarize_link_retry,
    )
except ImportError:
    from collect_metrics import (  # noqa: E402
        APPoller, MOVING_AVG_WINDOW, calculate_channel_occupancy,
        calculate_station_deltas, parse_ap_cycle, summarize_stations, summarize_link_efficiency, summarize_link_retry,
    )
try:
    from scripts.switch_advisor import SwitchAdvisor  # noqa: E402
    from scripts.cause_advisor import EXT, OWN, CandidateRunner, CauseAdvisor, SteerRunner  # noqa: E402
except ImportError:
    from switch_advisor import SwitchAdvisor  # noqa: E402
    from cause_advisor import EXT, OWN, CandidateRunner, CauseAdvisor, SteerRunner  # noqa: E402

# utils/ap_features.py AP_FEATURE_COLUMNS 와 반드시 일치 (번들 자립을 위해 인라인).
AP_FEATURE_COLUMNS = (
    "throughput_mbps",
    "channel_occupancy_percent",
    "tx_retry_ratio",
    "rssi_dbm",
    "rssi_delta_db",
    "rssi_moving_avg_dbm",
    "sta_tx_bitrate_mean",
)

WINDOW_SIZE = 12  # matches utils.ap_features.WINDOW_SIZE + the [1,12,7] ONNX (10->12, 2026-09-01).
LABEL_NAMES = {0: "정상", 1: "경고", 2: "혼잡", 3: "심각"}


def parse_args() -> argparse.Namespace:
    here = Path(__file__).resolve().parent
    ck = PROJECT_ROOT / "checkpoints" / "ap_v2_redesign2_24sess_20260928" / "selected"  # 배포 모델 (2026-09-28, 24세션)
    # 저장소면 checkpoints/, 번들이면 스크립트 옆에 onnx·scaler가 있음.
    default_model = ck / "ap_early_exit_fixed_unified_int8_v2.onnx"
    if not default_model.exists():
        default_model = here / "ap_early_exit_fixed_unified_int8_v2.onnx"
    default_scaler = PROJECT_ROOT / "data" / "ap_metrics_v2_redesign2" / "scaler_params.json"
    if not default_scaler.exists():
        default_scaler = here / "scaler_params.json"
    if MT6000:  # MT6000 배포 모델 (2026-10-18, m1~m14) — 점유율에 AP 송신이 포함돼 Opal 모델·스케일러와 섞지 않는다
        mk = PROJECT_ROOT / "checkpoints" / "ap_v2_mt6k_20261018" / "selected"
        if not mk.exists():  # Pi 번들: 스크립트 옆 mt6k/ 폴더
            mk = here / "mt6k"
        default_model, default_scaler = mk / "ap_early_exit_fixed_unified_int8_v2.onnx", mk / "scaler_params.json"
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--model", type=Path, default=default_model,
                   help="unified ONNX (라벨 + exit_point 2-output). 기본 = 배포 INT8 Fixed θ.")
    p.add_argument("--scaler", type=Path, default=default_scaler)
    p.add_argument("--confirm", type=int, default=3,
                   help="확정 라벨을 바꾸려면 원시 예측이 몇 회 연속 일치해야 하는가 (히스테리시스).")
    p.add_argument("--raw", action="store_true", help="feature 원시값도 매 줄에 출력")
    p.add_argument("--no-switch", action="store_true", help="채널 전환 판단·다운링크 우세 표시 끄기")
    p.add_argument("--release", type=int, default=30, help="전환 알림 뒤 심각 없이 이만큼 폴링이 지나야 다음 알림")
    p.add_argument("--persist", type=int, default=60, help="알림 뒤 심각이 이만큼 폴링 이어지면 '심각 지속' 알림 1회")
    p.add_argument("--channel", type=int, default=1, help="현재 2.4GHz 채널 (명령 후보 문구용)")
    p.add_argument("--event-log", type=Path, default=None, help="전환 알림을 JSONL로 저장할 파일")
    p.add_argument("--mt6000", action="store_true",
                   help="MT6000(순정 OpenWrt): 인터페이스 phy0-ap0 · MT6000 배포 모델 · 원인 3분류 · 전환 명령 후보 생성")
    p.add_argument("--no-cause", action="store_true", help="원인 3분류·전환 후보 생성 끄기")
    p.add_argument("--min-interval", type=float, default=1.0, help="폴링 최소 간격 초 (학습 데이터 약 1초)")
    p.add_argument("--gen-cooldown", type=float, default=600,
                   help="전환 후보 실측 뒤 이만큼 초 동안 다시 안 돌림 (스캔·CSA로 AP가 잠깐 채널을 비우므로)")
    p.add_argument("--margin", type=float, default=15.0, help="최선 후보 외부 몫이 지금보다 이만큼 pt 낮아야 전환 권고")
    p.add_argument("--apply-switch", action="store_true",
                   help="전환 권고가 나면 실제로 CSA 전환 (기본은 명령 후보만 표시)")
    p.add_argument("--apply-steer", action="store_true",
                   help="원인이 우리 부하면 2.4GHz에서 가장 많이 쓰는 기기를 실제로 5GHz로 옮김 (기본은 후보만 표시)")
    p.add_argument("--steer-keep", nargs="*", default=[], help="5GHz로 옮기면 안 되는 기기 MAC (예: 노트북)")
    p.add_argument("--steer-cooldown", type=float, default=300, help="5GHz 유도 뒤 이만큼 초 동안 다시 안 함")
    p.add_argument("--link-thr", type=float, default=1.6,
                   help="약한 링크 의심 문턱 — 기기 중 최대 바이트당 송신 시간(µs/B)의 최근 5폴링 중앙값 (MT6000 전용, 10-18 잠정: "
                        "m1~m14 idle 가까이 0.9~1.0 · 멀리 1.1~1.3 · m10 2.2)")
    return p.parse_args()


def normalize(feats: dict[str, float], scaler: dict[str, dict[str, float]]) -> np.ndarray:
    out = np.empty(len(AP_FEATURE_COLUMNS), dtype=np.float32)
    for i, name in enumerate(AP_FEATURE_COLUMNS):
        lo, hi = scaler[name]["min"], scaler[name]["max"]
        v = 0.0 if hi == lo else (feats[name] - lo) / (hi - lo)
        out[i] = min(1.0, max(0.0, v))
    return out


def softmax(x: np.ndarray) -> np.ndarray:
    e = np.exp(x - x.max())
    return e / e.sum()


def main() -> None:
    args = parse_args()
    scaler = json.loads(args.scaler.read_text(encoding="utf-8"))
    sess = ort.InferenceSession(str(args.model), providers=["CPUExecutionProvider"])
    in_name = sess.get_inputs()[0].name
    has_exit = len(sess.get_outputs()) > 1

    print(f"모델 : {args.model.name}")
    print(f"feature ({len(AP_FEATURE_COLUMNS)}) : {', '.join(AP_FEATURE_COLUMNS)}")
    print(f"확정 라벨 히스테리시스 : {args.confirm}회 연속")
    print("AP 폴링 시작... (Ctrl-C 종료)\n")

    poller = APPoller()

    window: deque[np.ndarray] = deque(maxlen=WINDOW_SIZE)
    occ_hist: deque[float] = deque(maxlen=3)
    retx_hist: deque[int] = deque(maxlen=MOVING_AVG_WINDOW)
    pkts_hist: deque[int] = deque(maxlen=MOVING_AVG_WINDOW)
    rssi_hist: deque[float] = deque(maxlen=MOVING_AVG_WINDOW)
    link_hist: deque[float] = deque(maxlen=5)  # 10-18: 원인 구분용 µs/B (모델 입력 아님)

    prev_stations = None
    prev_active = prev_busy = None
    prev_rssi = None
    prev_time = None
    last_cycle_id = -1

    raw_streak: deque[int] = deque(maxlen=args.confirm)
    confirmed = None
    advisor = None if args.no_switch else SwitchAdvisor(release=args.release, persist=args.persist,
                                                        current_channel=args.channel)
    if advisor:
        print(f"채널 전환 판단 : 최근 3폴링 중 2번 심각 → 알림 1회, 해제 {args.release}폴링, 지속 {args.persist}폴링\n")

    def log_event(obj: dict) -> None:
        if args.event_log:
            with args.event_log.open("a", encoding="utf-8") as f:
                f.write(json.dumps({"time": time.strftime("%Y-%m-%d %H:%M:%S"), **obj}, ensure_ascii=False) + "\n")

    cause_adv = None if args.no_cause else CauseAdvisor()
    runner = steer = None
    if cause_adv:
        def on_done(r: CandidateRunner) -> None:
            print(f"{time.strftime('%H:%M:%S')}  ⇄ {r.text()}")
            log_event({"kind": "candidates", **r.summary()})
        runner = CandidateRunner(cooldown_s=args.gen_cooldown, margin=args.margin, apply=args.apply_switch, on_done=on_done)
        steer = SteerRunner(cooldown_s=args.steer_cooldown, apply=args.apply_steer, keep=args.steer_keep, on_done=on_done)
    cause = {"available": False}
    gen_was_running = False

    try:
        while True:
            if prev_time is not None:   # 12-02: 학습 데이터처럼 약 1초 간격 (MT6000 busybox는 'sleep 0.5'를 거부해 원격 루프가 0.2초로 돎)
                time.sleep(max(0.0, prev_time + args.min_interval - time.time()))
            cycle = poller.wait_for_new_cycle(last_cycle_id)
            if cycle is None:
                print(f"  AP 폴링 대기 (재연결 {poller.reconnects}회)...")
                continue
            last_cycle_id, text = cycle
            station, survey = parse_ap_cycle(text)
            if station is None:
                print("  연결된 station 없음")
                continue
            cur_active, cur_busy, *_ = survey
            now = time.time()

            signal_avg, n_clients, _bmin, sta_bitrate_mean, *_ = summarize_stations(station, prev_stations)  # 6개 반환(09-12 expected thr·MCS 추가) 대응, 09-29 수정
            occ_raw, _ = calculate_channel_occupancy(prev_active, prev_busy, cur_active, cur_busy)
            occ_hist.append(occ_raw)
            occupancy = median(occ_hist)

            rx_d, tx_d, retr_d, fail_d, pkts_d = calculate_station_deltas(prev_stations, station)
            elapsed = (now - prev_time) if prev_time else 0.0
            throughput = round((rx_d + tx_d) * 8 / elapsed / 1_000_000, 2) if elapsed > 0 else 0.0

            retx_hist.append(retr_d + fail_d)
            pkts_hist.append(pkts_d)
            retx_sum = sum(retx_hist)
            denom = retx_sum + sum(pkts_hist)
            tx_retry_ratio = round(retx_sum / denom, 4) if denom >= 50 else 0.0

            cur_rssi = signal_avg
            rssi_delta = 0.0 if prev_rssi is None else cur_rssi - prev_rssi
            rssi_hist.append(cur_rssi)
            rssi_moving_avg = sum(rssi_hist) / len(rssi_hist)

            feats = {
                "throughput_mbps": throughput,
                "channel_occupancy_percent": round(occupancy, 2),
                "tx_retry_ratio": tx_retry_ratio,
                "rssi_dbm": round(cur_rssi, 2),
                "rssi_delta_db": round(rssi_delta, 2),
                "rssi_moving_avg_dbm": round(rssi_moving_avg, 2),
                "sta_tx_bitrate_mean": round(sta_bitrate_mean, 1),
            }

            # 10-18 원인 구분(모델 입력 아님): 같은 양을 보내는 데 시간이 더 걸리는 기기 = 약한 링크 의심.
            # 혼잡 판정이 나와도 점유율이 낮고 이 값이 높으면 채널 전환보다 기기 위치·로밍 확인이 맞다.
            link_v, link_mac = summarize_link_efficiency(station, prev_stations)
            if link_v is not None:
                link_hist.append(link_v)
            link_med = median(link_hist) if link_hist else None
            link_weak = link_med is not None and link_med >= args.link_thr
            feats_extra = {"sta_max_us_per_byte": round(link_v, 3) if link_v is not None else None,
                           "link_us_per_byte_med5": round(link_med, 3) if link_med is not None else None,
                           "sta_worst_link": link_mac, "link_weak_suspect": link_weak}
            # 10-19: 부하 중 후보 — 기기별 재전송 비율 최댓값(문턱 미정, 표시·기록만)
            retry_v, retry_mac, _ = summarize_link_retry(station, prev_stations)
            feats_extra.update({"sta_max_retry_ratio": round(retry_v, 3) if retry_v is not None else None,
                                "sta_worst_retry": retry_mac})

            # 10-20 원인 3분류 (모델 입력 아님). 후보 실측 중엔 AP가 다른 채널을 다녀오므로 멈추고, 끝나면 이력을 새로 쌓는다.
            if cause_adv:
                if runner.running or steer.running:
                    gen_was_running = True
                else:
                    if gen_was_running:
                        cause_adv.reset(); gen_was_running = False
                    cause = cause_adv.update_counters(survey, station, prev_stations, elapsed)

            prev_stations, prev_active, prev_busy = station, cur_active, cur_busy
            prev_rssi, prev_time = cur_rssi, now

            window.append(normalize(feats, scaler))

            ts = time.strftime("%H:%M:%S")
            raw_str = ""
            if args.raw:
                raw_str = (f"  [occ {feats['channel_occupancy_percent']:.0f}% "
                           f"thr {feats['throughput_mbps']:.0f}M "
                           f"retry {feats['tx_retry_ratio']*100:.0f}% "
                           f"rssi {feats['rssi_dbm']:.0f} "
                           f"bitrate {feats['sta_tx_bitrate_mean']:.0f} "
                           f"µs/B {feats_extra['link_us_per_byte_med5'] if feats_extra['link_us_per_byte_med5'] is not None else '-'} "
                           f"sta_retry {'-' if retry_v is None else f'{retry_v*100:.0f}%({retry_mac})'}]")

            if len(window) < WINDOW_SIZE:
                print(f"{ts}  창 채우는 중 {len(window)}/{WINDOW_SIZE}{raw_str}")
                continue

            x = np.stack(window)[None, :, :].astype(np.float32)
            outs = sess.run(None, {in_name: x})
            logits = np.asarray(outs[0]).reshape(-1)
            exit_pt = int(np.asarray(outs[1]).reshape(-1)[0]) if has_exit else None
            probs = softmax(logits)
            raw_label = int(probs.argmax())

            raw_streak.append(raw_label)
            changed = False
            if len(raw_streak) == args.confirm and len(set(raw_streak)) == 1:
                if raw_streak[0] != confirmed:
                    confirmed = raw_streak[0]
                    changed = True
            shown = confirmed if confirmed is not None else raw_label

            flip = "  <- 확정 변경" if changed else ""
            exit_str = f" exit{exit_pt}" if exit_pt else ""
            p_str = " ".join(f"{p:.2f}" for p in probs)
            events = advisor.update(raw_label, feats["throughput_mbps"], feats["channel_occupancy_percent"]) if advisor else []
            dl_str = "  [다운링크 우세 — 판정 불확실]" if advisor and advisor.downlink_dominant() else ""
            link_str = (f"  [약한 링크 의심: {link_mac} µs/B {link_med:.2f} — 채널 전환보다 위치·로밍 확인]"
                        if link_weak and feats["channel_occupancy_percent"] < 75 else "")
            cause_str = ""
            if runner and (runner.running or steer.running):
                cause_str = f"  [{(runner if runner.running else steer).text()}]"
            elif cause.get("ready") and max(shown, raw_label) >= 1:   # 원인은 경고 이상일 때만 의미 있음
                cause_str = f"  [원인 {cause['cause']} (우리 {cause['own']:.0f}% · 외부 {cause['ext']:.0f}%) → {cause['action']}]"
            print(
                f"{ts}  혼잡: {LABEL_NAMES[shown]}({shown})"
                f"  [원시 {LABEL_NAMES[raw_label]}({raw_label}) p={probs[raw_label]:.2f}]"
                f"  P(정/경/혼/심)=[{p_str}]"
                f"{exit_str} clients={n_clients}{flip}{dl_str}{link_str}{cause_str}{raw_str}"
            )
            for ev in events:
                print(f"{ts}  ⚠ {ev.message}")
                cands = ev.candidates
                if ev.kind == "switch" and cause.get("ready"):
                    # 원인을 아는 AP: 이웃 간섭일 때만 후보 실측, 아니면 전환 대신 그 원인의 조치
                    if cause["cause"] == EXT:
                        cands = []
                        if runner.start():
                            print(f"           원인 외부 간섭 (외부 {cause['ext']:.0f}% > 우리 {cause['own']:.0f}%) → 전환 후보 실측 시작 (약 90초)")
                        else:
                            print(f"           원인 외부 간섭 — 후보 실측 쿨다운 {runner.cooldown_left():.0f}초 남음. 지난 결과: {runner.text() or '-'}")
                    elif cause["cause"] == OWN:
                        cands = [f"채널 전환 보류 — 원인 우리 부하 (우리 {cause['own']:.0f}% ≥ 외부 {cause['ext']:.0f}%) → 5GHz 유도"]
                        if steer.start():
                            print("           원인 우리 부하 → 2.4GHz에서 가장 많이 쓰는 기기를 5GHz로 유도 시작")
                        else:
                            print(f"           5GHz 유도 쿨다운 {steer.cooldown_left():.0f}초 남음. 지난 결과: {steer.text() or '-'}")
                    else:
                        cands = [f"채널 전환 보류 — 원인 {cause['cause']}: {cause['action']}"]
                for c in cands:
                    print(f"           후보: {c}")
                log_event({"kind": ev.kind, "message": ev.message, "candidates": cands, "cause": cause,
                           "raw_label": raw_label, "probs": [round(float(v), 4) for v in probs],
                           "features": feats, "link": feats_extra, "downlink_dominant": advisor.downlink_dominant()})

    except KeyboardInterrupt:
        print("\n종료.")
    finally:
        poller.stop()


if __name__ == "__main__":
    main()
