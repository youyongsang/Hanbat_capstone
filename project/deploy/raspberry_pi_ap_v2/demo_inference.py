"""AP 텔레메트리 폴링 → 7-feature → window 12 → ONNX(unified INT8) 추론 루프.

live_congestion.py 와 동일 로직 (victim 프로브 없음). `inference_loop()`가 백그라운드 스레드로
돌면서 `demo_state._state`를 갱신하고 SSE 구독자에게 `demo_state._broadcast()`로 뿌린다.
"""
from __future__ import annotations

import json
import os
import re
import time
from collections import deque
from statistics import median

import numpy as np
import onnxruntime as ort

import demo_state
try:  # 2026-10-01: 채널 전환 판단·다운링크 우세 표시 (live_congestion.py와 같은 모듈)
    from scripts.switch_advisor import SwitchAdvisor
    from scripts.cause_advisor import EXT, OWN, CandidateRunner, CauseAdvisor, SteerRunner, stations_from_csv
except ImportError:
    from switch_advisor import SwitchAdvisor
    from cause_advisor import EXT, OWN, CandidateRunner, CauseAdvisor, SteerRunner, stations_from_csv
from demo_state import (
    ARGS, WINDOW, FEATURES, LABELS, MOVING_AVG_WINDOW,
    APPoller, calculate_channel_occupancy, calculate_station_deltas,
    parse_ap_cycle, summarize_stations,
)


def softmax(x: np.ndarray) -> np.ndarray:
    e = np.exp(x - x.max())
    return e / e.sum()


def occ_label(occ_pct: float) -> int:
    """라벨 공식(congestion_label_redesign)의 점유율 축 단계 — 앵커 40%=경고 0.25, 55%=혼잡 0.5, 75%=심각 0.75."""
    return 0 if occ_pct < 40 else 1 if occ_pct < 55 else 2 if occ_pct < 75 else 3


def switch_candidates(ev, cause: dict, runner, steer=None) -> list[str]:
    """2026-10-20: 원인을 아는 AP(MT6000)면 전환 알림의 후보를 원인에 맞게 바꾼다 (live_congestion.py와 같은 규칙).
    외부 간섭 → 후보 채널 실측(runner, 재생 모드면 None이라 생략), 우리 부하 → 5GHz 유도(steer, 10-22),
    약한 기기 → 전환 보류 + 그 원인의 조치."""
    if ev.kind != "switch" or not cause.get("ready"):
        return ev.candidates
    if cause["cause"] == OWN:
        if steer is None:
            if ARGS.band == "5g":   # 12-02: 5GHz 서버엔 옮겨 갈 대역이 없음
                return ["우리 부하 — 채널을 옮겨도 우리 기기 몫은 따라와요 (전환 보류)"]
            return ["우리 부하 — 5GHz 유도 (재생 모드라 생략)"]
        if steer.start():
            return ["우리 부하 — 채널 대신 가장 많이 쓰는 기기를 5GHz로 유도 시작"]
        return [f"우리 부하 — 5GHz 유도 쿨다운 {steer.cooldown_left():.0f}초 남음. 지난 결과: {steer.text() or '-'}"]
    if cause["cause"] != EXT:
        return [f"채널 전환 보류 — 원인 {cause['cause']}: {cause['action']}"]
    if runner is None:
        return ["외부 간섭 — 전환 후보 실측 (재생 모드라 생략)"]
    if not getattr(ARGS, "auto_find", False):   # 12-02: 자동 실측이 채널을 옮겨 다니며 연결을 끊어서 기본은 버튼으로만
        return ["외부 간섭 — '더 나은 채널 찾기'를 눌러 후보 채널을 재 보세요"]
    if runner.start():
        return ["외부 간섭 — 전환 후보 실측 시작 (약 90초)"]
    return [f"외부 간섭 — 후보 실측 쿨다운 {runner.cooldown_left():.0f}초 남음. 지난 결과: {runner.text() or '-'}"]


def advice_state(cause: dict, runner, level: int, steer=None, channel: int | None = None) -> dict:
    """화면용 원인·조치 묶음. 원인은 경고 이상일 때만 보낸다(정상일 때 '외부 > 우리'는 의미 없음).
    12-02: 전파 사용 비율(우리·외부)과 지금 채널은 단계와 상관없이 늘 보낸다 — 채널을 옮겨 정상이 되면
    카드가 통째로 사라져 옮긴 채널의 외부 몫을 볼 수 없었음."""
    out = {"available": bool(cause.get("available"))}
    if cause.get("ready"):
        out["air"] = {"own": cause["own"], "ext": cause["ext"], "channel": channel}
    if cause.get("ready") and level >= 1:
        out.update({k: cause[k] for k in ("cause", "own", "ext", "weak_sta", "action")})
    # 가장 최근에 시작한 조치(채널 후보 실측 / 5GHz 유도)를 보여 준다
    active = [r for r in (runner, steer) if r is not None and r.state != "idle"]
    if active:
        r = max(active, key=lambda r: (r.running, r.started or 0))
        out["gen"] = {**r.summary(), "text": r.text()}
    return out


_IN_USE = re.compile(r"frequency:\s*(\d+)\s*MHz\s*\[in use\]")


def channel_in_use(text: str) -> int | None:
    """survey dump의 '[in use]' 주파수 → 채널 번호 (12-02, 채널을 옮긴 뒤 화면에 지금 채널 표시)."""
    m = _IN_USE.search(text or "")
    if not m:
        return None
    f = int(m.group(1))
    return 14 if f == 2484 else (f - 2407) // 5 if f < 3000 else (f - 5000) // 5


def norm(feats: dict, scaler: dict) -> np.ndarray:
    out = np.empty(len(FEATURES), dtype=np.float32)
    for i, k in enumerate(FEATURES):
        lo, hi = scaler[k]["min"], scaler[k]["max"]
        v = 0.0 if hi == lo else (feats[k] - lo) / (hi - lo)
        out[i] = min(1.0, max(0.0, v))
    return out


def replay_loop() -> None:
    """--replay: 수집된 세션 CSV의 7-feature를 라이브와 같은 경로(정규화 → window → ONNX → 표시 히스테리시스 + 전환 판단)로
    흘려보낸다. CSV의 label(정답)도 화면에 같이 보낸다. 파일 끝에 닿으면 처음부터 반복."""
    import csv
    scaler = json.loads(ARGS.scaler.read_text(encoding="utf-8"))
    sess = ort.InferenceSession(str(ARGS.model), providers=["CPUExecutionProvider"])
    in_name = sess.get_inputs()[0].name
    while True:
        for path in ARGS.replay:
            rows = list(csv.DictReader(path.open(encoding="utf-8")))
            win: deque = deque(maxlen=WINDOW); streak: deque = deque(maxlen=ARGS.confirm)
            confirmed = None; advisor = SwitchAdvisor(band=ARGS.band, iface=os.environ.get("AP_INTERFACE", "wlan0")); events: deque = deque(maxlen=6)
            cause_adv = CauseAdvisor() if "channel_bss_rx_time_percent" in rows[0] else None; cause = {"available": False}
            for r in rows:
                t0 = time.time()
                try:
                    feats = {k: float(r[k]) for k in FEATURES}
                except (KeyError, ValueError):
                    continue
                clients = int(float(r.get("connected_clients") or 0))
                truth = r.get("label")
                if cause_adv and r.get("channel_bss_rx_time_percent") not in (None, ""):   # MT6000 CSV: 원인 3분류 재생
                    cause = cause_adv.update_pct(float(r["channel_occupancy_percent"]), float(r["channel_tx_time_percent"]),
                                                 float(r["channel_bss_rx_time_percent"]),
                                                 stations_from_csv(r.get("sta_retry_detail"), r.get("sta_airtime_detail"),
                                                                   float(r.get("poll_interval_s") or 1)))
                win.append(norm(feats, scaler))
                if len(win) < WINDOW:
                    with demo_state._lock:
                        demo_state._state = {"ready": False, "msg": f"재생 {path.name} · 창 채우는 중 {len(win)}/{WINDOW}",
                                             "features": feats, "clients": clients, "replay": path.name}
                    demo_state._broadcast(demo_state._state)
                    time.sleep(max(0.0, ARGS.replay_interval - (time.time() - t0)))
                    continue
                outs = sess.run(None, {in_name: np.stack(win)[None, :, :].astype(np.float32)})
                probs = softmax(np.asarray(outs[0]).reshape(-1))
                exit_pt = int(np.asarray(outs[1]).reshape(-1)[0]) if len(outs) > 1 else None
                raw = int(probs.argmax()); streak.append(raw)
                if len(streak) == ARGS.confirm and len(set(streak)) == 1 and streak[0] != confirmed:
                    confirmed = streak[0]
                shown = confirmed if confirmed is not None else raw
                new_events = []
                for ev in advisor.update(raw, feats["throughput_mbps"], feats["channel_occupancy_percent"]):
                    e = {"ts": r.get("timestamp", "")[-8:], "kind": ev.kind, "message": ev.message,
                         "candidates": switch_candidates(ev, cause, None)}
                    events.appendleft(e); new_events.append(e)
                with demo_state._lock:
                    demo_state._state = {
                        "ready": True, "ts": r.get("timestamp", "")[-8:], "replay": path.name,
                        "truth": int(float(truth)) if truth not in (None, "") else None, "truth_src": "csv",
                        "label": shown, "label_name": LABELS[shown], "raw_label": raw, "raw_name": LABELS[raw],
                        "probs": [round(float(p), 3) for p in probs], "exit": exit_pt, "clients": clients,
                        "features": feats, "load": dict(demo_state._load_state),
                        "switch_active": advisor.active, "downlink": advisor.downlink_dominant(),
                        "persist_sent": advisor.persist_sent, "events": list(events), "new_events": new_events, "band": ARGS.band,
                        "advice": advice_state(cause, None, max(shown, raw)),
                        "actions": bool(ARGS.mt6000),   # 10-22: 재생에서도 버튼 모양은 보임(누르면 "실시간에서만" 안내)
                    }
                demo_state._broadcast(demo_state._state)
                time.sleep(max(0.0, ARGS.replay_interval - (time.time() - t0)))


def inference_loop() -> None:
    if ARGS.replay:
        return replay_loop()
    scaler = json.loads(ARGS.scaler.read_text(encoding="utf-8"))
    sess = ort.InferenceSession(str(ARGS.model), providers=["CPUExecutionProvider"])
    in_name = sess.get_inputs()[0].name
    poller = APPoller()
    demo_state._poller = poller   # 12-02: 서버 종료 때 AP 측정 SSH를 같이 끊으려고(안 끊으면 AP 안 반복문이 남아 CPU를 먹음)

    win: deque = deque(maxlen=WINDOW)
    occ_h: deque = deque(maxlen=3)
    retx_h: deque = deque(maxlen=MOVING_AVG_WINDOW)
    pkts_h: deque = deque(maxlen=MOVING_AVG_WINDOW)
    rssi_h: deque = deque(maxlen=MOVING_AVG_WINDOW)
    streak: deque = deque(maxlen=ARGS.confirm)

    prev_st = prev_active = prev_busy = prev_rssi = prev_time = None
    last_id = -1
    confirmed = None
    stale_since = time.time()
    advisor = SwitchAdvisor(band=ARGS.band, iface=os.environ.get("AP_INTERFACE", "wlan0"))
    events: deque = deque(maxlen=6)   # 최근 알림 (화면 경보판용)
    # 2026-10-20 원인 3분류·전환 후보 (MT6000만 BSS 수신 시간을 내므로 Opal에선 cause available=False로 조용히 꺼짐)
    cause_adv = CauseAdvisor(); cause: dict = {"available": False}; gen_was_running = False

    def on_gen_done(r) -> None:
        e = {"ts": time.strftime("%H:%M:%S"), "kind": "candidates", "message": r.text(), "candidates": []}
        events.appendleft(e)
    # 12-02: 5GHz 서버(--band 5g, AP_INTERFACE=phy1-ap0)도 MT6000(순정 OpenWrt, phy*-ap* 이름)이면 채널 찾기·옮기기를 켠다.
    # 5GHz 유도(steer)는 2.4GHz 서버에만 — 5GHz에선 옮겨 갈 대역이 없다.
    mt_ap = ARGS.mt6000 or os.environ.get("AP_INTERFACE", "").startswith("phy")
    runner = CandidateRunner(cooldown_s=ARGS.gen_cooldown, verify=ARGS.find_verify, apply=ARGS.apply_switch,
                             scan_gap=ARGS.find_gap, air_gap=ARGS.find_air,
                             on_done=on_gen_done) if mt_ap else None
    steer = SteerRunner(apply=ARGS.apply_steer, keep=ARGS.steer_keep, on_done=on_gen_done) if ARGS.mt6000 else None
    if mt_ap:
        demo_state._actions = {"runner": runner, "steer": steer}

    while True:
        if prev_time is not None:   # 12-02: 학습 데이터처럼 약 1초 간격 (MT6000 원격 루프는 sleep 없이 0.2초로 돎)
            time.sleep(max(0.0, prev_time + ARGS.min_interval - time.time()))
        cyc = poller.wait_for_new_cycle(last_id)
        if cyc is None:
            if time.time() - stale_since > 15:   # 2026-10-06: 6→15초 — 부하 중 폴링이 몇 초 늦는 것만으로 "AP 응답 없음"이 깜빡이던 것 완화
                with demo_state._lock:
                    demo_state._state = {"ready": False, "msg": f"AP 응답 없음 (재연결 {poller.reconnects}회)"}
                demo_state._broadcast(demo_state._state)
            continue
        stale_since = time.time()
        last_id, text = cyc
        station, survey = parse_ap_cycle(text)
        if station is None:
            # 2026-10-06: 이 대역에 붙은 기기가 하나도 없으면 station 파싱이 None — 예전엔 조용히 건너뛰어 화면이
            # "시작 중"에 멈췄다(서버 두 개 리허설에서 5GHz 쪽). 대기 상태를 알리고, 기기가 다시 붙으면 창을 새로 채운다.
            win.clear(); prev_st = prev_active = prev_busy = prev_rssi = prev_time = None
            with demo_state._lock:
                demo_state._state = {"ready": False, "msg": "이 대역에 접속한 기기 없음 · 대기", "clients": 0, "band": ARGS.band}
            demo_state._broadcast(demo_state._state)
            continue
        cur_active, cur_busy, *_ = survey
        now = time.time()

        # summarize_stations는 2026-09-12 feature 실험으로 6-tuple 반환(expected
        # throughput/MCS 추가) — 데모는 아직 7-feature 그대로라 뒤 2개는 무시.
        signal_avg, n_clients, _mn, bitrate_mean, _exp_thr, _mcs = summarize_stations(station, prev_st)
        occ_raw, _ = calculate_channel_occupancy(prev_active, prev_busy, cur_active, cur_busy)
        occ_h.append(occ_raw)
        occ = median(occ_h)

        rx_d, tx_d, retr_d, fail_d, pkts_d = calculate_station_deltas(prev_st, station)
        elapsed = (now - prev_time) if prev_time else 0.0
        thr = round((rx_d + tx_d) * 8 / elapsed / 1e6, 2) if elapsed > 0 else 0.0

        retx_h.append(retr_d + fail_d)
        pkts_h.append(pkts_d)
        denom = sum(retx_h) + sum(pkts_h)
        retry = round(sum(retx_h) / denom, 4) if denom >= 50 else 0.0

        rssi = signal_avg
        rssi_d = 0.0 if prev_rssi is None else rssi - prev_rssi
        rssi_h.append(rssi)
        rssi_ma = sum(rssi_h) / len(rssi_h)

        feats = {
            "throughput_mbps": thr, "channel_occupancy_percent": round(occ, 2),
            "tx_retry_ratio": retry, "rssi_dbm": round(rssi, 2),
            "rssi_delta_db": round(rssi_d, 2), "rssi_moving_avg_dbm": round(rssi_ma, 2),
            "sta_tx_bitrate_mean": round(bitrate_mean, 1),
        }
        if runner is not None and (runner.running or (steer is not None and steer.running)):   # 후보 실측·5GHz 유도 중엔 AP가 다른 채널을 다녀오므로 원인 판정 멈춤
            gen_was_running = True
        else:
            if gen_was_running:
                cause_adv.reset(); gen_was_running = False
            cause = cause_adv.update_counters(survey, station, prev_st, elapsed)
        prev_st, prev_active, prev_busy = station, cur_active, cur_busy
        prev_rssi, prev_time = rssi, now
        win.append(norm(feats, scaler))

        if len(win) < WINDOW:
            with demo_state._lock:
                demo_state._state = {"ready": False, "msg": f"창 채우는 중 {len(win)}/{WINDOW}",
                          "features": feats, "clients": n_clients}
            demo_state._broadcast(demo_state._state)
            continue

        x = np.stack(win)[None, :, :].astype(np.float32)
        outs = sess.run(None, {in_name: x})
        probs = softmax(np.asarray(outs[0]).reshape(-1))
        exit_pt = int(np.asarray(outs[1]).reshape(-1)[0]) if len(outs) > 1 else None
        raw = int(probs.argmax())
        streak.append(raw)
        if len(streak) == ARGS.confirm and len(set(streak)) == 1 and streak[0] != confirmed:
            confirmed = streak[0]
        shown = confirmed if confirmed is not None else raw
        new_events = []
        for ev in advisor.update(raw, feats["throughput_mbps"], feats["channel_occupancy_percent"]):
            e = {"ts": time.strftime("%H:%M:%S"), "kind": ev.kind, "message": ev.message,
                 "candidates": switch_candidates(ev, cause, runner, steer)}
            events.appendleft(e); new_events.append(e)

        with demo_state._lock:
            demo_state._state = {
                "ready": True, "ts": time.strftime("%H:%M:%S"),
                # 2026-10-08 정답 비교 패널(A안): 라벨 공식의 점유율 축만으로 낸 단계(앵커 40/55/75%). 업링크 시연에선 심각이
                # 거의 점유율 원인이라 실측 정답에 가깝다. B안(victim 프로브 실측)을 붙이면 truth_src가 "probe"로 바뀐다.
                "truth": occ_label(feats["channel_occupancy_percent"]), "truth_src": "occupancy",
                "label": shown, "label_name": LABELS[shown],
                "raw_label": raw, "raw_name": LABELS[raw],
                "probs": [round(float(p), 3) for p in probs],
                "exit": exit_pt, "clients": n_clients,
                "features": feats, "load": dict(demo_state._load_state),
                "switch_active": advisor.active, "downlink": advisor.downlink_dominant(),
                "persist_sent": advisor.persist_sent, "events": list(events), "new_events": new_events, "band": ARGS.band,
                "advice": advice_state(cause, runner, max(shown, raw), steer, channel_in_use(text)),
                "actions": demo_state._actions is not None,
            }
        demo_state._broadcast(demo_state._state)
