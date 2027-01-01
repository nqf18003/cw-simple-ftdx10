"""CW Simple FTDX10（日本語名: CW最小限 FTDX10）

FTDX10 に USB（CAT）でつなぎ、TX クラリファイア（TX CLAR）で送信周波数だけをずらす。
受信周波数はそのまま（RX CLAR は OFF）。ほかに受信周波数のつまみ、キーヤー・ブレークイン・
CW スピード・RF パワー、フィルター、ログソフト用の中継（仮想 COM）がある。画面は日本語と英語を切り替えられる。

使う CAT コマンド（FTDX10 CAT Operation Reference Manual より）:
  ID;              → ID0761;   つながっている無線機が FTDX10 か確かめる
  IF;              → 状態（VFO-A 周波数・CLAR のずれ・RX/TX CLAR の ON/OFF）
  VS;              → VS0（VFO-A を使っている）／VS1（A/B ボタンで VFO-B）
  OI;              → VFO-B の状態（IF と同じ形）。B のときは IF の代わりにこれを読み、周波数は FB で変える
  CF001+0500;      CLAR のずれを +500 Hz にする（P1=0 MAIN, P2=0, P3=1 周波数）
  CF00001000;      RX CLAR OFF・TX CLAR ON（P3=0 設定, P4=RX, P5=TX）
  CF00000000;      RX CLAR OFF・TX CLAR OFF
  RC;              CLAR のずれを 0 に戻す
  （予備）RU/RD/RT/XT … CF が効かなかったときに使う
"""

import atexit
import ctypes
import json
import math
import os
import re
import select
import socket
import subprocess
import sys
import threading
import time
import tkinter as tk
import unicodedata
from decimal import Decimal, ROUND_HALF_UP
from tkinter import ttk, messagebox, simpledialog

try:
    import serial
    import serial.tools.list_ports
except ImportError:  # selftest だけなら無くても動くようにする
    serial = None

VERSION = "2.11.0"
# rigctld（Hamlib。WSJT-X に付いている rigctld-wsjtx.exe）経由でつなぐとき（v2.10.0）。無線機の COM ポートは rigctld が持ち、
# このソフトと WSJT-X（無線機「Hamlib NET rigctl」）が、パソコンの中の TCP で同時に使う
RIGCTLD = "rigctld"               # 「COM ポート」の一覧と設定ファイルでの名前
RIGCTLD_ADDR = ("127.0.0.1", 4532)
RIGCTLD_TIMEOUT_S = 1.0           # 返事を待つ時間。WSJT-X の命令の順番待ちがあるので、直接つなぐとき（0.3 秒）より長くする
RIGCTLD_OFF_CHECK_S = 3.0         # 電源を入れる前に、切れているか確かめる時間。入っていれば WSJT-X が動いていても 1 秒以内に答える
RIGCTLD_POWER_ASK_S = 40          # rigctld に頼んだ「電源を入れる」の答えを待つ最長（Hamlib は 12～21 秒かかる）
RIGCTLD_MODEL = 1042              # Hamlib の機種番号（一覧には、この機種の rigctld だけを出す）
RIGCTLD_STOP_CODE = 77            # 電源を入れるために rigctld を閉じるときの終了コード（rigctld_FTDX10.bat が見て、窓を閉じる）
RIGCTLD_BOOT_WAIT_S = 25          # 直接電源を入れてから、無線機の返事を待つ最長
RIGCTLD_POWER_WAIT_S = 45         # 電源を入れた後に待つ秒数。rigctld は電源を入れる命令に 10 秒くらいかかる
BAUDS = [38400, 19200, 9600, 4800]
TUNE_STEPS = (1, 10, 100, 1000)  # つまみの「1目盛り」（Hz）
MAX_OFFSET = 9990  # FTDX10 のクラリファイアは ±9.99 kHz
POLL_MS = 500       # 周波数・モード・ずれを読み直す間隔（v2.3.0 で 1000 → 500。本体のダイヤルへの反応を速く）
SUSPECT_S = 2.0     # 周波数・ずれを送ってからこの秒数のうちに A/B が切り替わったら、両方の VFO のずれを疑って覚えた値に戻す
CW_EVERY = 2       # CW・パワー・フィルターは、読み直し何回に 1 回読むか（2 → 約 1 秒ごと。前と同じ）
DEFAULT_OFFSET = 0  # 数字でない値を直すときのずらす量（v2.4.0 から起動時は 0）
KNOB_SIZE = 215      # つまみの大きさ（ピクセル）
# 文字は役割ごとに決める（v2.9.0）。ここに無いもの（枠の名前・選択肢・ふつうのボタン・説明）は Windows の標準（Yu Gothic UI 9）
FONT_TITLE = ("Yu Gothic UI", 16, "bold")  # ソフトの名前
FONT_VALUE = ("Yu Gothic UI", 14, "bold")  # 送信オフセットの値
FONT_ITEM = ("Yu Gothic UI", 10, "bold")   # 項目の名前とその値、色の付くボタン
FONT_FREQ = ("Consolas", 22, "bold")       # 周波数（桁がそろう等幅の書体）
DEG_PER_STEP = 10    # つまみを何度回すと 1 目盛り進むか
TUNE_SEND_MS = 60    # つまみを回したとき、この間隔でまとめて無線機に送る
TUNE_HOLD_S = 0.8    # 回し終わってから、この秒数は無線機の値を読みに行かない
RESTORE_GAP_S = 3.0  # 送信のずれが外れていたとき、戻しに行く間隔の最短
FREQ_CHANGE_WINDOW_S = 4.0  # 周波数を変えてからこの秒数の間にずれが外れたら「無線機が外した」と考えて戻す
# 周波数を変える CAT コマンド（中継でログソフトから来たら、上の「周波数を変えた」に数える）
FREQ_CHANGE_CODES = {"FA", "FB", "BS", "BU", "BD", "UP", "DN", "SV", "MA", "MB", "QR", "CH", "VM", "BA", "AB"}
FREQ_MIN, FREQ_MAX = 30_000, 75_000_000  # FTDX10 の受信範囲 30 kHz ～ 75 MHz
WPM_MIN, WPM_MAX = 4, 60     # KS コマンドの範囲
PWR_MIN, PWR_MAX = 5, 100    # PC コマンドの範囲（W）
PWR_PRESETS = (5, 10, 20, 50, 100)
RELAY_MS = 20                # 中継用の仮想 COM を見に行く間隔
# 電源（CAT の PS コマンド）。電源を入れるときは、ダミーの文字で起こしてから 1～2 秒の間に PS1; を送る決まり。
CMD_POWER_ON = "PS1;"
CMD_POWER_OFF = "PS0;"
POWER_WAKE_MS = 1300         # ダミーを送ってから PS1; を送るまで（1～2 秒の間）
POWER_RETRY_MS = 1500        # 電源を入れた後、接続を試す間隔
POWER_PROBE_S = 0.1          # 待っている間、ID; の返事を待つ時間（短くして画面が止まらないように）
POWER_OFF_CHECK_MS = 700     # PS0; を送ってから、切れたか（ID; に答えなくなったか）確かめるまで
POWER_OFF_TRIES = 3          # 切れていなければ、この回数まで PS0; を送り直す
NO_ANSWER_LIMIT = 4          # 読み直し（0.5 秒ごと＋返事待ち 0.3 秒）で、続けてこの回数（約 3 秒）返事が無ければ「電源が切れた」と考えて切断する
VS_GIVE_UP = 5               # 一度も VS に答えないまま、この回数続けて読めなければ「VS の無い無線機」と考えて聞くのをやめる
POWER_WAIT_S = 15            # 電源を入れた後、この秒数つながらなければあきらめる

# フィルター（CAT 説明書の SH・RF より）
WIDTH_SSB = (300, 400, 600, 850, 1100, 1200, 1500, 1650, 1800, 1950, 2100, 2250,
             2400, 2450, 2500, 2600, 2700, 2800, 2900, 3000, 3200, 3500, 4000)   # SH 01～23
WIDTH_CW = (50, 100, 150, 200, 250, 300, 350, 400, 450, 500, 600, 800,
            1200, 1400, 1700, 2000, 2400, 3000)                                 # SH 01～18（CW・RTTY・PSK）
ROOFING = (("1", "12 kHz"), ("2", "3 kHz"), ("4", "500 Hz"), ("5", "300 Hz"))    # 設定は RF0 + この数字
ROOF_HZ = {"1": 12000, "2": 3000, "4": 500, "5": 300}
# 読んだときの答え（RF0 + P3）。6～A が返ることがあるので、設定の数字に読みかえる
ROOFING_ANSWER = {"1": "1", "2": "2", "4": "4", "5": "5", "6": "1", "7": "2", "9": "4", "A": "5"}

# 中継（仮想 COM）で、どのコマンドが「読み出し」かを見分けるための表（CAT 説明書より）
# 読み出しのときに付く文字の数。表にないコマンドは 0（例: 'FA;'）。
READ_PARAMS = {c: 1 for c in ("AG BC CT DT GT IS KM LM MD ML NA NB NL NR OS PA PB PR "
                              "RA RF RG RI RL RM SF SH SM SQ").split()}
READ_PARAMS.update({"BP": 2, "CF": 3, "CN": 2, "CO": 2, "EM": 2, "EX": 6, "MR": 3, "MT": 3, "SS": 2})
# 設定だけで、返事が来ないコマンド
SET_ONLY = set("AB AM BA BD BM BS BU CH DN ED EN EU KY MA MB MW QI QR QS RC RD RU SV UP VM ZI".split())

MODES = {"1": "LSB", "2": "USB", "3": "CW-U", "4": "FM", "5": "AM", "6": "RTTY-L",
         "7": "CW-L", "8": "DATA-L", "9": "RTTY-U", "A": "DATA-FM", "B": "FM-N",
         "C": "DATA-U", "D": "AM-N", "E": "PSK", "F": "DATA-FM-N"}

# モードのボタン（v2.7.0）: (表示, コマンド)。スペクトラムと同じで、低い側の L が左・高い側の U が右
CW_MODES = (("CW-L", "MD07;"), ("CW-U", "MD03;"))
# バンドのボタン（v2.5.0）: (表示, BS コマンドの番号, 下端 Hz, 上端 Hz)。上下端は「今いるバンド」のボタンに色を付けるため
BANDS = (("1.8", "00", 1_800_000, 2_000_000), ("3.5", "01", 3_500_000, 4_000_000), ("7", "03", 7_000_000, 7_300_000),
         ("10", "04", 10_100_000, 10_150_000), ("14", "05", 14_000_000, 14_350_000), ("18", "06", 18_068_000, 18_168_000),
         ("21", "07", 21_000_000, 21_450_000), ("24", "08", 24_890_000, 24_990_000), ("28", "09", 28_000_000, 29_700_000),
         ("50", "10", 50_000_000, 54_000_000))

# 画面の文字（日本語, 英語）。{ } の中は、あとで数字などが入る。
TEXTS = {
    "app_name": ("CW最小限 FTDX10", "CW Simple FTDX10"),
    "lang_btn": ("English", "日本語"),
    "power_on": ("電源を入れる", "Power ON"),
    "power_off": ("電源を切る", "Power OFF"),
    "power_busy": ("電源を入れ中…", "Powering on..."),
    "q_close_power_off": ("無線機の電源も切りますか？\n\n"
                          "はい: 電源を切ってから閉じます\nいいえ: 電源は入れたまま閉じます\nキャンセル: 閉じません",
                          "Turn the radio off too?\n\n"
                          "Yes: turn it off, then close\nNo: close and leave it on\nCancel: do not close"),
    "e_close_power_off": ("無線機の電源を切れなかったので、閉じるのをやめました。\n\n{msg}",
                          "The radio could not be turned off, so the program was not closed.\n\n{msg}"),
    "q_power_off": ("無線機の電源を切りますか？", "Turn the radio off?"),
    "power_off_busy": ("電源を切り中…", "Powering off..."),
    "m_powering_off": ("無線機の電源を切っています…", "Turning the radio off..."),
    "m_power_off_fail": ("電源を切る命令を {n} 回送りましたが、無線機が切れませんでした。もう一度押すか、無線機の電源スイッチで切ってください。",
                         "The power-off command was sent {n} times, but the radio stayed on. Press again, or use the radio's power switch."),
    "m_no_answer": ("無線機の返事がなくなったので切断しました（無線機の電源が切れたようです）。",
                    "The radio stopped answering, so it was disconnected (it seems to be turned off)."),
    "m_already_off": ("無線機の電源は、すでに切れています（返事がありません）。",
                      "The radio is already off (no answer)."),
    "m_already_on": ("無線機の電源はすでに入っていたので、そのまま接続しました。",
                     "The radio was already on, so it was connected."),
    "m_power_off": ("無線機の電源を切りました。", "The radio was turned off."),
    "m_powering_on": ("{port} から無線機の電源を入れています…", "Turning the radio on via {port}..."),
    "m_rigctld_restart": ("rigctld をいったん閉じて、無線機の電源を入れています。入ったら開き直します…",
                          "Closing rigctld for a moment to turn the radio on. It will be reopened…"),
    "rigctld_running": ("（動いています）", "(running)"),
    "rigctld_enter": ("rigctld の番号を入れる…", "Enter a rigctld port…"),
    "q_rigctld_tcp": ("rigctld のポート番号（-t の数字）:", "rigctld port number (the -t value):"),
    "m_power_wait": ("無線機が立ち上がるのを待っています…（{n} 秒）", "Waiting for the radio to start... ({n} s)"),
    "m_power_on_fail": ("電源を入れる命令を送りましたが、無線機の返事がありません。\n"
                        "無線機の電源が切れていると USB の COM ポートが使えない場合や、速さ（bps）が無線機の CAT RATE と違う場合があります。"
                        "無線機の電源スイッチで入れてから「接続」を押してください。",
                        "The power-on command was sent, but the radio did not answer.\n"
                        "The USB COM port may not work while the radio is off, or the speed (bps) may not match the radio's CAT RATE. "
                        "Turn the radio on with its power switch, then press \"Connect\"."),
    "m_port_open_fail": ("{port} を開けませんでした: {e}", "Could not open {port}: {e}"),
    "f_conn": ("接続（USB）", "Connection (USB)"),
    "com_port": ("COM ポート", "COM port"),
    "refresh": ("更新", "Refresh"),
    "baud": ("速さ (bps)", "Speed (bps)"),
    "connect": ("接続", "Connect"),
    "disconnect": ("切断", "Disconnect"),
    "relay": ("中継", "Relay"),
    "relay_hint": ("↑ ログソフト用の仮想 COM（com0com）", "↑ Virtual COM for the logger (com0com)"),
    "relaying": ("中継中", "Relaying"),
    "relay_failed": ("失敗", "Failed"),
    "relay_stopped": ("停止", "Stopped"),
    "f_offset": ("送信オフセット（TX CLAR）", "TX offset (TX CLAR)"),
    "x10": ("×10（±1000 Hz）", "×10 (±1000 Hz)"),
    "clar_chk": ("TX CLAR", "TX CLAR"),
    "wheel_rev": ("ホイール反転", "Reverse wheel"),
    "offset_hint": ("無線機の CLAR と連動します", "Linked with CLAR on the radio"),
    "f_status": ("周波数（つまみ、または受信の数字をクリックして変更）", "Frequency (turn the knob, or click the RX digits)"),
    "rx": ("受信", "RX"),
    "tx": ("送信", "TX"),
    "step": ("1目盛り", "Step"),
    "f_band": ("バンド・モード", "Band / Mode"),
    "band": ("バンド (MHz)", "Band (MHz)"),
    "m_freq_edit": ("周波数を入力するか貼り付けて、Enter で決定（Esc でやめる）。7012.5（kHz）でも 7.0125（MHz）でも入ります。",
                    "Type or paste a frequency and press Enter (Esc to cancel). 7012.5 (kHz) or 7.0125 (MHz)."),
    "paste": ("貼り付け", "Paste"),
    "m_freq_set": ("周波数を {v} Hz にしました。", "Frequency set to {v} Hz."),
    "m_freq_bad": ("周波数として読めないか、範囲（30 kHz～75 MHz）の外です。", "Not a frequency, or outside 30 kHz - 75 MHz."),
    "mode": ("モード", "Mode"),
    "m_mode": ("モードを {v} にしました。", "Mode set to {v}."),
    "m_band": ("{v} MHz バンドに切り替えました。", "Changed to the {v} MHz band."),
    "txd_shift": ("RX {d:+d} Hz", "RX {d:+d} Hz"),
    "txd_same": ("RX と同じ", "Same as RX"),
    "clar_line": ("CLAR {o:+d} Hz ／ RX CLAR {rx} ／ TX CLAR {tx}",
                  "CLAR {o:+d} Hz / RX CLAR {rx} / TX CLAR {tx}"),
    "f_cw": ("CW・送信パワー", "CW / TX power"),
    "keyer": ("キーヤー", "Keyer"),
    "bkin": ("ブレークイン", "Break-in"),
    "wpm": ("CW スピード  {v} WPM", "CW speed  {v} WPM"),
    "pwr": ("RF パワー  {v} W", "RF power  {v} W"),
    "f_filter": ("フィルター", "Filter"),
    "roofing": ("ルーフィング", "Roofing"),
    "width": ("WIDTH  {v} Hz", "WIDTH  {v} Hz"),
    "width_none": ("WIDTH  このモードでは変更不可", "WIDTH  not adjustable in this mode"),
    "width_default": ("WIDTH  標準", "WIDTH  default"),
    # 画面の一番下のお知らせ
    "blank": (" ", " "),
    "m_start": ("COM ポートを選んで「接続」を押してください。", "Choose the COM port and press \"Connect\"."),
    "m_wpm": ("CW スピードを {v} WPM にしました。", "CW speed set to {v} WPM."),
    "m_pwr": ("RF パワーを {v} W にしました。", "RF power set to {v} W."),
    "m_width": ("フィルターの幅を {v} Hz にしました。", "Filter width set to {v} Hz."),
    "m_roof": ("ルーフィングフィルターを {v} にしました。", "Roofing filter set to {v}."),
    "m_round": ("周波数を {step} Hz 単位にそろえました（{a} → {b} Hz）。",
                "Frequency rounded to {step} Hz ({a} → {b} Hz)."),
    "m_toggle": ("{name}を {state} にしました。", "{name} turned {state}."),
    "m_lost": ("通信が切れました: {e}", "Connection lost: {e}"),
    "m_relay_noport": ("仮想 COM（com0com）が見つかりません。", "No virtual COM port (com0com) found."),
    "m_relay_same": ("中継には、無線機とは別の COM ポート（com0com の仮想 COM）を選んでください。",
                     "For relaying, choose a COM port other than the radio's (a com0com virtual port)."),
    "m_relay_open_fail": ("中継用の {port} を開けませんでした: {e}", "Could not open {port} for relaying: {e}"),
    "m_relaying": ("{port} で中継中。ログソフトは対になる COM へ。", "Relaying on {port}. Connect the logger to its paired COM."),
    "m_relay_stopped": ("中継が止まりました: {e}", "Relay stopped: {e}"),
    "m_disconnected": ("切断しました。", "Disconnected."),
    "e_noport": ("COM ポートが見つかりません。USB ケーブルと無線機の電源を確かめてください。",
                 "No COM port found. Check the USB cable and that the radio is turned on."),
    "m_connecting": ("{port} に接続しています…", "Connecting to {port}..."),
    "m_conn_fail": ("つながりませんでした。", "Could not connect."),
    "e_conn_fail": ("{port} で無線機の返事がありません。\n\n"
                    "・「Enhanced COM Port」の方を選んでいますか\n"
                    "・無線機の電源は入っていますか\n"
                    "・ほかのソフト（WSJT-X など）がこのポートを使っていませんか\n\n"
                    "くわしく: {info}",
                    "No answer from the radio on {port}.\n\n"
                    "- Did you choose the \"Enhanced COM Port\"?\n"
                    "- Is the radio turned on?\n"
                    "- Is another program (e.g. WSJT-X) using this port?\n\n"
                    "Details: {info}"),
    "e_rigctld_fail": ("rigctld（{addr}）につながらないか、無線機の返事がありません。\n\n"
                       "・rigctld を先に起動しましたか\n"
                       "・無線機の電源は入っていますか\n"
                       "・rigctld の COM ポート（Enhanced COM Port）と速さは合っていますか\n\n"
                       "くわしく: {info}",
                       "Could not connect to rigctld ({addr}), or the radio did not answer.\n\n"
                       "- Did you start rigctld first?\n"
                       "- Is the radio turned on?\n"
                       "- Are rigctld's COM port (Enhanced COM Port) and speed correct?\n\n"
                       "Details: {info}"),
    "m_connected_rigctld": ("rigctld 経由でつながりました。{note}", "Connected via rigctld.{note}"),
    "m_connected": ("{port}・{baud} bps でつながりました。{note}", "Connected on {port} at {baud} bps.{note}"),
    "note_not_ftdx10": ("（FTDX10 以外の答え: {info}）", " (answer is not from an FTDX10: {info})"),
    "e_offset_range": ("ずらす量は ±{max} Hz までです。", "The offset must be within ±{max} Hz."),
    "m_restored": ("送信オフセットを {hz:+d} Hz に戻しました。", "TX offset set back to {hz:+d} Hz."),
    "m_clar_set_off": ("TX CLAR を OFF・オフセット 0 にしました。", "TX CLAR OFF, offset 0."),
    "m_shifted": ("送信を {hz:+d} Hz ずらしました（受信はそのまま）。", "TX shifted by {hz:+d} Hz (RX unchanged)."),
    "m_mismatch": ("設定を送りましたが、無線機の状態が思ったとおりになっていません。無線機の表示を確かめてください。",
                   "Settings were sent, but the radio is not in the expected state. Please check the radio."),
    "m_follow": ("無線機の CLAR に合わせました（{hz:+d} Hz）。", "Followed the radio's CLAR ({hz:+d} Hz)."),
    "m_clar_off": ("TX CLAR が OFF です。", "TX CLAR is OFF."),
}


def app_dir():
    if getattr(sys, "frozen", False):
        return os.path.dirname(sys.executable)
    return os.path.dirname(os.path.abspath(__file__))


SETTINGS_PATH = os.path.join(app_dir(), "cw_simple_settings.json")
CAT_LOG_PATH = os.path.join(app_dir(), "cat_log.txt")
CAT_LOG = None   # --catlog で起動したときだけ、無線機とのやりとりを cat_log.txt に書く（不具合を調べるため。周波数などだけ）


def catlog(text):
    if CAT_LOG:
        CAT_LOG.write(f"{time.strftime('%H:%M:%S')}.{int(time.time() * 1000) % 1000:03d} {text}\n")
        CAT_LOG.flush()
OLD_SETTINGS_PATH = os.path.join(app_dir(), "ftdx10_clar_settings.json")  # v1.x の名前。あれば引き継ぐ


# ---------------------------------------------------------------- CAT の文字列

def cmd_set_offset(hz):
    """CLAR のずれ（Hz）を設定するコマンド。例: +500 → 'CF001+0500;'"""
    hz = int(hz)
    if abs(hz) > MAX_OFFSET:
        raise ValueError(f"ずらす量は ±{MAX_OFFSET} Hz までです")
    sign = "-" if hz < 0 else "+"
    return f"CF001{sign}{abs(hz):04d};"


def cmd_clar_switch(rx_on, tx_on):
    return f"CF000{int(bool(rx_on))}{int(bool(tx_on))}000;"


def cmd_set_freq(hz, vfo="A"):
    """周波数を設定するコマンド。例: 7041000 → 'FA007041000;'（VFO-B なら 'FB007041000;'）"""
    return f"F{'B' if vfo == 'B' else 'A'}{int(hz):09d};"


def parse_freq(text):
    """入力・貼り付けた文字を周波数（Hz）にする。読めない・範囲の外なら None（v2.6.0）。
    単位（MHz・kHz・Hz）があればそれに従う。無ければ数の大きさで見分ける: 75 以下は MHz、75000 以下は kHz、100 万以上は Hz。
    例: '7012.5'・'7.0125'・'7,012.5 kHz'・'7012500'・'7.012.500'（この画面の表示の形）→ 7012500"""
    t = re.sub(r"\s", "", unicodedata.normalize("NFKC", str(text))).lower()
    m = re.fullmatch(r"(.*?)(mhz|khz|hz)?", t)
    num, unit = m[1], m[2]
    if re.fullmatch(r"\d{1,2}\.\d{3}\.\d{3}", num):
        num, unit = num.replace(".", ""), "hz"
    elif re.fullmatch(r"\d{1,3}(,\d{3})+(\.\d+)?", num):
        num = num.replace(",", "")
    if not re.fullmatch(r"[0-9]{1,8}(\.[0-9]{1,9})?", num):
        return None
    v = Decimal(num)
    if not unit:
        if 75000 < v < 1_000_000:  # 144300（kHz）のような、この無線機に無いバンドの周波数を Hz と取り違えない
            return None
        unit = "mhz" if v <= 75 else "khz" if v <= 75000 else "hz"
    hz = int((v * {"mhz": 1_000_000, "khz": 1000, "hz": 1}[unit]).to_integral_value(ROUND_HALF_UP))
    return hz if FREQ_MIN <= hz <= FREQ_MAX else None


def band_of(hz):
    """周波数がどのバンドか（BANDS の表示の文字）。どれでもなければ None。例: 7008000 → '7'"""
    return next((name for name, _, lo, hi in BANDS if lo <= hz <= hi), None)


def round_to_step(hz, step):
    """step 単位で四捨五入（.5 は切り上げ）。例: 7006880, 100 → 7006900 ／ 7006880, 1000 → 7007000"""
    return int((int(hz) + step // 2) // step * step)


def step_for_freq(hz):
    """周波数の一番下の 0 でない桁に合う「1目盛り」。例: 7008715 → 1、7008710 → 10、7008700 → 100、7008000 → 1000"""
    hz = int(hz)
    for step in (1, 10, 100):
        if hz % (step * 10):
            return step
    return 1000


def width_table_for(mode):
    """モードに合ったフィルター幅の表（SH の 01～ に対応する Hz）。幅を変えられないモードは None。"""
    if mode in ("LSB", "USB", "DATA-L", "DATA-U"):
        return WIDTH_SSB
    if mode in ("CW-U", "CW-L", "RTTY-L", "RTTY-U", "PSK"):
        return WIDTH_CW
    return None


def width_top_index(table, roof_hz):
    """ルーフィングの幅を超えない、いちばん広い幅が表の何番目か（1 から数える。少なくとも 1）。"""
    return max(1, sum(1 for w in table if w <= roof_hz))


def cmd_set_width(i):
    """フィルター幅を設定するコマンド。例: 13 → 'SH0013;'（P1=0, P2=0, P3=13）"""
    return f"SH00{int(i):02d};"


def is_read_cmd(cmd):
    """中継で受けたコマンドが「読み出し」（無線機から返事が来る）かどうか。
    読み出しの形はコマンドごとに決まった数の文字だけ付く（例: 'FA;'・'MD0;'・'EX010101;'）。"""
    code, body = cmd[:2].upper(), cmd[2:-1]
    if code in SET_ONLY:
        return False
    return len(body) == READ_PARAMS.get(code, 0)


def split_cmds(buf):
    """受け取った文字をコマンドごとに分ける。→ (コマンドのリスト, 残り)"""
    parts = buf.split(";")
    cmds = [p.strip() + ";" for p in parts[:-1] if p.strip()]
    return cmds, parts[-1].lstrip()


def is_cat_cmd(cmd):
    """中継で受けたものが CAT コマンドの形（英字 2 文字で始まる、ふつうの文字だけ）か。
    ログソフトの機種の設定違いなどで来る文字化けは、無線機に渡さず捨てる（v2.4.1）。"""
    return cmd.isascii() and cmd.isprintable() and cmd[:2].isalpha()


def clean_settings(data):
    """設定ファイルの中身がこわれていても起動できるように、おかしい値を取り除く（無ければ初めの値になる）。"""
    if not isinstance(data, dict):
        return {}
    data = dict(data)
    for key, ok in (("baud", BAUDS), ("tune_step", TUNE_STEPS)):
        if data.get(key) not in ok:
            data.pop(key, None)
    for key in ("port", "relay_port"):
        if not isinstance(data.get(key), str):
            data.pop(key, None)
    tcp = data.get("rigctld_tcp")
    if type(tcp) is not int or not 0 < tcp < 65536:
        data.pop("rigctld_tcp", None)
    return data


def parse_if(ans):
    """IF（VFO-A）・OI（VFO-B）の答え（28 文字）を読む。読めなければ None。"""
    if not ans or ans[:2] not in ("IF", "OI") or not ans.endswith(";") or len(ans) < 23:
        return None
    try:
        freq = int(ans[5:14])
        offset = int(ans[14:19])  # '+0500' のような形
    except ValueError:
        return None
    return {
        "freq": freq,
        "offset": offset,
        "rx_clar": ans[19] == "1",
        "tx_clar": ans[20] == "1",
        "mode": MODES.get(ans[21], "?"),
    }


def snap(v, step, limit):
    """v を step の倍数に丸め、±limit の中に収める。例: snap(37, 10, 100) → 40"""
    try:
        v = float(v)
    except (TypeError, ValueError):
        v = DEFAULT_OFFSET
    v = int(round(v / step)) * step
    return max(-limit, min(limit, v))


def fmt_freq(hz):
    """14250000 → '14.250.000'"""
    s = f"{hz:,}".replace(",", ".")
    return s


# ---------------------------------------------------------------- 無線機との通信

def parse_rigctlds(text):
    """動いている rigctld の一覧（1 行に「プロセス番号 TAB 実行ファイル TAB 起動の命令」）を読む"""
    found = []
    for line in text.splitlines():
        pid, _, rest = line.partition("\t")
        exe, _, cmd = rest.partition("\t")
        if not pid.strip().isdigit() or not cmd:
            continue
        opt = lambda short, long: re.search(rf'\s(?:-{short}\s*|--{long}[= ])"?(?:\\\\\.\\)?([\w.:]+)', cmd)
        tcp, com, baud, model = opt("t", "port"), opt("r", "rig-file"), opt("s", "serial-speed"), opt("m", "model")
        num = lambda m, default: int(m.group(1)) if m and m.group(1).isdigit() else default
        com = com.group(1).upper() if com and com.group(1).upper().startswith("COM") else None
        found.append({"pid": int(pid), "exe": exe, "cmd": cmd, "tcp": num(tcp, 4532), "com": com,
                      "baud": num(baud, None), "model": num(model, None)})
    return found


def find_rigctlds():
    """このパソコンで動いている rigctld を調べる（約 1 秒かかる）"""
    ps = ("[Console]::OutputEncoding = [Text.Encoding]::UTF8; Get-CimInstance Win32_Process -Filter \"Name LIKE 'rigctld%'\" | "
          "ForEach-Object { \"$($_.ProcessId)`t$($_.ExecutablePath)`t$($_.CommandLine)\" }")
    try:
        got = subprocess.run(["powershell.exe", "-NoProfile", "-NonInteractive", "-Command", ps], stdin=subprocess.DEVNULL,
                             capture_output=True, timeout=8, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        return parse_rigctlds(got.stdout.decode("utf-8", "replace").lstrip("\ufeff"))
    except (OSError, subprocess.SubprocessError):
        return []


# 電源が切れている間に WSJT-X が聞くと、rigctld はその返事待ちで長く止まり、「電源を入れる」の順番が来ない。たまった命令（送信など）が
# 電源の入った後で無線機に届くこともあった（にせ無線機で確かめた）。そこで、電源を入れるときは rigctld をいったん閉じて
# 古い命令ごと消し、COM ポートに直接送り、立ち上がったら同じ命令で開き直す（ユーザーの承諾ずみ 2027-01-01）。
stopped_rigctld = []   # 閉じて、まだ開き直していない rigctld


def stop_rigctld(info):
    stopped_rigctld.append(info)
    try:
        os.kill(info["pid"], RIGCTLD_STOP_CODE)   # Windows では、終了コード RIGCTLD_STOP_CODE で終わらせる
    except OSError:
        stopped_rigctld.remove(info)
        raise


@atexit.register
def resume_rigctld():
    """閉じた rigctld を、同じ命令で開き直す（窓は最小化）。途中でこのソフトを閉じたときも、終わる前に行う"""
    while stopped_rigctld:
        info = stopped_rigctld.pop()
        try:
            ctypes.windll.kernel32.SetDllDirectoryW(None)   # exe 版: このソフトの DLL の置き場所を引き継がせない
            si = subprocess.STARTUPINFO(dwFlags=subprocess.STARTF_USESHOWWINDOW, wShowWindow=7)   # 最小化・手前に出さない
            subprocess.Popen(info["cmd"], executable=info["exe"] or None, cwd=os.path.dirname(info["exe"]) or None,
                             creationflags=subprocess.CREATE_NEW_CONSOLE, startupinfo=si)
        except OSError:
            pass   # 開き直せなければ、つなぐときに「rigctld につながりません」と出る


def rigctld_ready(wait):
    """rigctld がつながりを受け付けるまで待つ"""
    end = time.monotonic() + wait
    while time.monotonic() < end:
        try:
            socket.create_connection(RIGCTLD_ADDR, 1).close()
            return True
        except OSError:
            time.sleep(0.1)
    return False


def power_on_direct(info, state):
    """rigctld を閉じ、COM ポートに直接、電源を入れる命令を送り、無線機が答えたら rigctld を開き直す（v2.11.0）。入ったら True。
    呼ぶ前に、無線機の返事が無い（電源が切れている）ことを確かめておく。画面とは別の糸で動く。"""
    stop_rigctld(info)
    r, start = None, time.monotonic()
    try:
        while r is None:
            try:
                r = Radio.open(info["com"], info["baud"] or 38400)
            except Exception:
                if time.monotonic() - start > 5:
                    return False
                time.sleep(0.05)
        alive = lambda: r.identify().startswith("ID")
        if alive():   # 入っていた。送信の途中で rigctld を閉じたかもしれないので、受信に戻す
            r.send("TX0;")
            return True
        r.send(CMD_POWER_ON)   # 1 回目は無線機を起こすためのダミー
        time.sleep(POWER_WAKE_MS / 1000)
        r.send(CMD_POWER_ON)
        start = time.monotonic()
        while time.monotonic() - start < RIGCTLD_BOOT_WAIT_S:
            state["say"] = ("m_power_wait", {"n": int(time.monotonic() - start)})
            if alive():
                return True
            time.sleep(0.2)
        return False
    except Exception:
        return False
    finally:
        if r:
            r.close()
        resume_rigctld()
        rigctld_ready(10)


class RigctldPort:
    """rigctld に TCP でつなぎ、シリアルポートと同じ使い方（write・read_until など）ができるようにしたもの（v2.10.0）。
    CAT コマンドは rigctld の「生のコマンドを通す」命令でそのまま渡す。
      読み出し: '+w FA;'         → 'send_cmd: FA;' 改行 'Reply: FA007041000;' NUL 'RPRT 0' 改行
      設定:     '+W FA007041000; 0' → 返事を 0 文字待つ = 待たない（'+w' で設定を送ると、来ない返事を毎回約 2 秒待ってしまう）"""

    def __init__(self, addr, timeout):
        self.addr, self.timeout = addr, max(timeout, RIGCTLD_TIMEOUT_S)
        self.sock, self.out = None, b""
        self.power_sent = False
        self.connect()

    def connect(self):
        self.sock = socket.create_connection(self.addr, self.timeout)
        self.sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)

    def close(self):
        if self.sock:
            self.sock.close()
            self.sock = None

    def flush(self):
        pass

    def reset_input_buffer(self):
        self.out = b""

    def write(self, data):
        cmd = data.decode("ascii")
        if cmd == CMD_POWER_ON:
            # 電源が切れている間、rigctld は生のコマンドを通さない。rigctld の電源を入れる命令（起こすダミーも送ってくれる）を
            # 1 回だけ頼む。10 秒くらいかかるので、終わるのは待たない（立ち上がったかは power_try_connect が見る）
            if not self.power_sent:
                if not self.sock:
                    self.connect()
                self.sock.sendall(b"+\\set_powerstat 1\n")
                self.power_sent = True
            return
        read = cmd.count(";") == 1 and is_read_cmd(cmd)
        if not self.sock:
            self.connect()
        self.sock.sendall((f"+w {cmd}\n" if read else f"+W {cmd} 0\n").encode("ascii"))
        buf, end = b"", time.monotonic() + self.timeout
        while not (m := re.search(rb"RPRT (-?\d+)\r?\n$", buf)):
            left = end - time.monotonic()
            try:
                if left <= 0:
                    raise TimeoutError
                self.sock.settimeout(left)
                got = self.sock.recv(4096)
            except TimeoutError:
                # 返事が無い（無線機の電源が切れたなど）。遅れて届く返事を次の返事と取り違えないように、次はつなぎ直す
                self.close()
                return
            if not got:
                self.close()
                raise ConnectionError("rigctld closed the connection")
            buf += got
        if read and m.group(1) == b"0":
            self.out += buf[:m.start()].partition(b"Reply: ")[2].rstrip(b"\0\r\n")

    def ask_alive(self):
        """無線機が ID に答えるか。答えが来なくても、つながりは残す（v2.10.2）。切ると rigctld に古いつながりとして残り、
        つなぎ直すたびに rigctld が電源を確かめて約 4 秒待たされる。続けて同じつながりで「電源を入れる」を頼む。"""
        try:
            self.sock.sendall(b"+w ID;\n")
            buf, end = b"", time.monotonic() + self.timeout
            while not re.search(rb"RPRT -?\d+\r?\n$", buf):
                self.sock.settimeout(max(0.01, end - time.monotonic()))
                got = self.sock.recv(4096)
                if not got:
                    return False
                buf += got
            return b"Reply: ID" in buf
        except OSError:
            return False

    def power_state(self):
        """頼んだ「電源を入れる」の答え。まだなら None、できたら True、断られた・切られたら False（待たない。v2.10.1）"""
        try:
            if not select.select([self.sock], [], [], 0)[0]:
                return None
            got = self.sock.recv(4096)
        except (OSError, ValueError, TypeError):
            return False
        self.out += got
        ans = self.out.partition(b"set_powerstat:")[2]   # その前にあるのは ask_alive の遅れた答え
        if not got or b"RPRT -" in ans:
            return False
        return True if b"RPRT 0" in ans else None

    def read_until(self, term):
        i = self.out.find(term)
        n = i + len(term) if i >= 0 else len(self.out)
        d, self.out = self.out[:n], self.out[n:]
        return d


class Radio:
    def __init__(self, port_obj):
        self.ser = port_obj
        self.vfo = "A"       # 今使っている VFO（A/B ボタンで B にすると "B"）
        self.vs_ok = True    # VS に答える無線機か（答えなければ聞くのをやめ、いつも A）
        self.vs_miss = 0     # 一度も VS に答えないまま、続けて読めなかった回数
        self.vs_seen = False  # 一度でも VS に正しく答えたか（答えたことがあれば、乱れても聞くのをやめない）

    @classmethod
    def open(cls, port, baud, timeout=0.3):
        if port == RIGCTLD:
            return cls(RigctldPort(RIGCTLD_ADDR, timeout))
        s = serial.Serial()
        s.port = port
        s.baudrate = baud
        s.bytesize = 8
        s.parity = "N"
        s.stopbits = 2  # FTDX10 の CAT は 8N2（1 でも多くの場合動く）
        s.timeout = timeout
        s.write_timeout = 1
        s.rtscts = False
        s.dsrdtr = False
        s.rts = True   # メニュー「CAT RTS = ENABLE」でも送れるように RTS を上げておく
        s.dtr = False  # DTR は PTT に使う設定があるので下げたまま
        s.open()
        return cls(s)

    def close(self):
        try:
            self.ser.close()
        except Exception:
            pass

    def send(self, cmd):
        catlog("> " + cmd)
        self.ser.write(cmd.encode("ascii"))
        self.ser.flush()

    def query(self, cmd):
        self.ser.reset_input_buffer()
        self.send(cmd)
        data = self.ser.read_until(b";")
        ans = data.decode("ascii", "replace").strip()
        catlog("< " + ans)
        return ans

    def identify(self):
        return self.query("ID;")

    def read_value(self, code):
        """'KS;' → 'KS025;' のような答えから '025' を取り出す。読めなければ None。"""
        ans = self.query(code + ";")
        if ans.startswith(code) and ans.endswith(";") and len(ans) > len(code) + 1:
            return ans[len(code):-1]
        return None

    def read_int(self, code):
        v = self.read_value(code)
        try:
            return int(v) if v is not None else None
        except ValueError:
            return None

    def relay(self, cmd):
        """中継: ほかのソフトから来たコマンドを無線機に渡し、返事（無いときは ''）を返す。"""
        code = cmd[:2].upper()
        if code == "AI":
            # 「自動で状態を送り続ける」機能は、返事が混ざって中継が乱れるので使わせない
            return "AI0;" if cmd.upper() == "AI;" else ""
        if is_read_cmd(cmd):
            return self.query(cmd)
        self.send(cmd)
        return ""

    def status(self):
        """今使っている VFO の状態を読む（v2.3.0）。FTDX10 の A/B ボタンは「使う VFO」を切り替え、IF はいつも A なので、
        先に VS で聞き、B なら OI を読む。結果に "vfo"（"A" か "B"）を足す。"""
        if self.vs_ok:
            v = self.ask_vs()
            if v:
                self.vfo = v
            elif v == "" and self.vs_seen:
                # 返事がまったく無い（電源が切れたなど）。IF も聞くと待ち時間で画面が長く固まるので、ここでやめる（v2.4.1）
                return None
            elif self.vs_seen:
                # 前は VS に答えていた。A/B を押した直後などに一瞬「?;」が返ることがある（2026-12-03 の記録）。
                # ここで聞くのをやめると、ずっと A しか表示しなくなる（2026-12-04 実機）→ 前の VFO のまま読む（v2.3.1）
                catlog(f"# VS の答えが乱れた。前の VFO {self.vfo} のまま読む")
            else:
                st = parse_if(self.query("IF;"))
                if st:  # IF には答えるのに VS に答えない
                    # つないだ瞬間だけ乱れることもあるので、何回か続いたら「VS の無い無線機」と考えて聞くのをやめる（v2.4.1）
                    self.vs_miss += 1
                    self.vs_ok, self.vfo = self.vs_miss < VS_GIVE_UP, "A"
                    st["vfo"] = "A"
                return st
        st = parse_if(self.query("OI;" if self.vfo == "B" else "IF;"))
        if st:
            st["vfo"] = self.vfo
        return st

    def vfo_changed(self):
        """VS で使っている VFO を聞き直す。前に読んだときから A/B が切り替わっていれば True（self.vfo も新しい方にする）。"""
        if not self.vs_ok:
            return False
        v = self.ask_vs()
        if v and v != self.vfo:
            self.vfo = v
            return True
        return False

    def ask_vs(self):
        """VS で使っている VFO を聞く。"A"・"B"、答えが乱れたら None、返事が無ければ ""。A/B を押した直後は「?;」が返ることがあるので、
        乱れたら少し待って 1 回だけ聞き直す（v2.3.1）。返事が無いときは聞き直さない（v2.4.1）。"""
        for i in range(2):
            ans = self.query("VS;")
            if ans.startswith("VS") and len(ans) >= 4 and ans[2] in "01":
                self.vs_seen = True
                return "B" if ans[2] == "1" else "A"
            if not ans:
                return ""
            if i == 0:
                time.sleep(0.05)
        return None

    def apply_tx_offset(self, hz):
        """送信だけ hz ずらす。成功したら IF の結果を返す。"""
        before = self.vfo
        self.send(cmd_set_offset(hz))
        self.send(cmd_clar_switch(rx_on=False, tx_on=True))
        st = self.status()
        if st and st["offset"] == hz and st["tx_clar"] and not st["rx_clar"]:
            return st
        if self.vfo != before:
            # 送っている間に A/B が切り替わった。合わないのは別の VFO を読んだから。予備（RC で 0 にしてから入れ直す）を
            # 送ると、新しい VFO のずれを壊すので送らない（v2.3.0）
            return st
        # 予備: 古い形のコマンドでやり直す
        self.send("RC;")
        if hz > 0:
            self.send(f"RU{hz:04d};")
        elif hz < 0:
            self.send(f"RD{-hz:04d};")
        self.send("RT0;")
        self.send("XT1;")
        return self.status()

    def set_clar_off(self):
        """TX CLAR を OFF にして、ずれを 0 にする（無線機の電源を入れたときと同じ状態。v2.4.0）。IF の結果を返す。"""
        self.send(cmd_set_offset(0) + cmd_clar_switch(rx_on=False, tx_on=False))
        return self.status()

    def clear(self):
        self.send(cmd_clar_switch(rx_on=False, tx_on=False))
        self.send("RC;")
        return self.status()


def registry_serial_ports():
    """Windows の「HARDWARE\\DEVICEMAP\\SERIALCOMM」から COM ポートを読む。
    com0com の仮想 COM（use Ports class なし）は pyserial の一覧に出ないが、ここには載っている。
    → {'COM20': '\\Device\\com0com10', ...}"""
    try:
        import winreg
    except ImportError:
        return {}
    found = {}
    try:
        with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, r"HARDWARE\DEVICEMAP\SERIALCOMM") as k:
            i = 0
            while True:
                try:
                    dev, port, _ = winreg.EnumValue(k, i)
                except OSError:
                    break
                found[str(port)] = str(dev)
                i += 1
    except OSError:
        pass
    return found


def port_sort_key(name):
    digits = "".join(ch for ch in name if ch.isdigit())
    return (0 if name.upper().startswith("COM") else 1, int(digits) if digits else 0, name)


def list_serial_ports():
    """COM ポートの一覧（'COM7  説明' の形）。FTDX10 の Enhanced COM Port を先頭にする。"""
    desc = {}
    if serial:
        for p in serial.tools.list_ports.comports():
            desc[p.device] = p.description or ""
    for port, dev in registry_serial_ports().items():
        if port not in desc:
            desc[port] = "com0com (virtual COM)" if "com0com" in dev.lower() else dev
    names = sorted(desc, key=port_sort_key)
    names.sort(key=lambda n: 0 if "Enhanced" in desc[n] else 1)
    return [f"{n}  {desc[n]}" for n in names]


def find_radio(port, first_baud):
    """選んだ速さから順に試し、ID0761 が返ってきたらつながったとする。"""
    order = [first_baud] + [b for b in BAUDS if b != first_baud]
    if port == RIGCTLD:  # 速さは rigctld が決めているので、1 回だけ試す
        order = order[:1]
    last_err = None
    for baud in order:
        try:
            r = Radio.open(port, baud)
        except Exception as e:  # ポートが使用中など
            last_err = e
            break
        try:
            ans = r.identify()
            if ans.startswith("ID"):
                return r, baud, ans
        except Exception as e:
            last_err = e
        r.close()
    return None, None, last_err


def probe_radio(port, baud):
    """選んだ速さ 1 つだけで、短く（POWER_PROBE_S 秒）ID; の返事を確かめる。電源を入れた後の待ち用。
    find_radio は 4 つの速さを順に試すので、返事が無いと約 1.2 秒画面が止まる。こちらは約 0.1 秒。
    PS1; はこの速さで送っているので、電源が入ったならこの速さで返事が来る。"""
    try:
        r = Radio.open(port, baud, timeout=POWER_PROBE_S)
    except Exception:
        return False
    try:
        return r.identify().startswith("ID")
    except Exception:
        return False
    finally:
        r.close()


# ---------------------------------------------------------------- 画面

class Knob(tk.Canvas):
    """マウスでつまんで回す、大きなつまみ。ホイールでも回せる。
    右回り（時計回り）で on_step(+n)、左回りで on_step(-n) を呼ぶ。"""

    RIDGES = 48
    DEAD = 0.15   # 中心からこの割合までは角度がふらつくので使わない

    def __init__(self, master, size, on_step, on_release=None):
        super().__init__(master, width=size, height=size, highlightthickness=0,
                         bg=master.winfo_toplevel().cget("bg"), cursor="hand2")
        self.size = size
        self.c = size / 2
        self.on_step = on_step
        self.angle = -math.pi / 2  # くぼみの位置（最初は真上）
        self.acc = 0.0
        self.prev = None
        r = size / 2 - 4
        self.r = r
        c = self.c
        # 外側のふち → 本体 → 中央の少し明るい面
        self.create_oval(c - r, c - r, c + r, c + r, fill="#1e1e1e", outline="#555", width=2)
        self.create_oval(c - r * 0.88, c - r * 0.88, c + r * 0.88, c + r * 0.88,
                         fill="#3a3a3a", outline="#222", width=2)
        self.create_oval(c - r * 0.62, c - r * 0.62, c + r * 0.62, c + r * 0.62,
                         fill="#474747", outline="#333")
        self.ridges = [self.create_line(0, 0, 0, 0, fill="#6a6a6a", width=2) for _ in range(self.RIDGES)]
        self.dimple = self.create_oval(0, 0, 0, 0, fill="#2a2a2a", outline="#888", width=2)
        self.redraw()
        self.bind("<ButtonPress-1>", self.press)
        self.bind("<B1-Motion>", self.drag)
        self.on_release = on_release
        self.bind("<ButtonRelease-1>", self.release)
        self.bind("<MouseWheel>", self.wheel)

    def redraw(self):
        c, r = self.c, self.r
        for i, line in enumerate(self.ridges):
            a = self.angle + i * 2 * math.pi / self.RIDGES
            self.coords(line, c + math.cos(a) * r * 0.89, c + math.sin(a) * r * 0.89,
                        c + math.cos(a) * r * 0.99, c + math.sin(a) * r * 0.99)
        dr, d = r * 0.11, r * 0.45
        x, y = c + math.cos(self.angle) * d, c + math.sin(self.angle) * d
        self.coords(self.dimple, x - dr, y - dr, x + dr, y + dr)

    def _near_center(self, p, q):
        """p から q へまっすぐ動かしたとき、中心のすぐ近くを通るか（中心からの座標）。"""
        dx, dy = q[0] - p[0], q[1] - p[1]
        d2 = dx * dx + dy * dy
        t = max(0.0, min(1.0, -(p[0] * dx + p[1] * dy) / d2)) if d2 else 0.0
        return math.hypot(p[0] + t * dx, p[1] + t * dy) < self.r * self.DEAD

    def press(self, e):
        self.prev = (e.x - self.c, e.y - self.c)

    def release(self, e):
        self.prev = None
        if self.on_release:
            self.on_release()

    def drag(self, e):
        old, self.prev = self.prev, (e.x - self.c, e.y - self.c)
        # 中心を横切ると角度が急に反対側へ変わり、周波数が大きく飛ぶ。そこは回したことにしない（v2.4.1）
        if old is None or self._near_center(old, self.prev):
            return
        a, b = (math.atan2(y, x) for x, y in (old, self.prev))
        d = (b - a + math.pi) % (2 * math.pi) - math.pi  # 画面は y が下向きなので + が時計回り
        self.turn(math.degrees(d))

    reverse = False  # ホイールの向きを反転する（「ホイール反転」のチェック。v2.4.0）

    def wheel(self, e):
        n = int(e.delta / 120) or (1 if e.delta > 0 else -1)
        if self.reverse:
            n = -n
        self.turn(n * DEG_PER_STEP)

    def turn(self, deg):
        self.angle += math.radians(deg)
        self.redraw()
        self.acc += deg
        steps = int(self.acc / DEG_PER_STEP)
        if steps:
            self.acc -= steps * DEG_PER_STEP
            self.on_step(steps)


def disable_ime():
    """このソフトでは日本語入力（IME）を使わないようにする。文字を打つ欄が無いので要らない。
    起動のたびに、左上の電源ボタンの上に日本語入力のバー（「日本語入力オフ」）が 1～2 秒出るのを防ぐ（ユーザー報告）。
    ウィンドウを作る前に呼ぶ。Windows 以外や失敗したときは何もしない。"""
    try:
        import ctypes
        ctypes.windll.imm32.ImmDisableIME(0xFFFFFFFF)  # このソフトのすべてのスレッド
    except Exception:
        pass


class App(tk.Tk):
    def __init__(self):
        disable_ime()
        super().__init__()
        self.resizable(False, False)
        # ウィンドウの左上とタスクバーのアイコン（exe なら exe に入れたアイコン、そうでなければ icon.ico）
        try:
            self.iconbitmap(default=sys.executable if getattr(sys, "frozen", False)
                            else os.path.join(app_dir(), "icon.ico"))
        except Exception:
            pass
        self.radio = None
        self.poll_job = None
        self.settings = self.load_settings()
        self.rigctlds, self.rigctld_search = [], None   # 動いている rigctld（find_rigctlds）
        if self.settings.get("rigctld_tcp"):
            self.set_rigctld_tcp(self.settings["rigctld_tcp"])
        self.lang = "en" if self.settings.get("lang") == "en" else "ja"
        self.i18n = []              # (部品, 文字のキー)。言語を切り替えたら書きかえる
        self.last_msg = ("m_start", {})
        self.relay_state = ("", "")  # (文字のキー, 色)

        pad = {"padx": 8, "pady": 4}

        # いちばん上: 名前と、言語の切り替えボタン
        top = ttk.Frame(self)
        top.grid(row=0, column=0, columnspan=2, sticky="ew", padx=8, pady=(6, 0))
        top.columnconfigure(1, weight=1)
        # 左上隅: 無線機の電源ボタン（つないでいないときは「入れる」、つないでいるときは「切る」）
        # キーヤーの ON/OFF と同じ色にする（電源が入っていれば緑、切れていれば灰色）ので、色を変えられる tk.Button
        self.power_btn = tk.Button(top, width=13, font=FONT_ITEM, command=self.power_pressed)
        self.power_btn.grid(row=0, column=0, sticky="w", padx=(0, 10))
        self.power_busy = False  # 電源を入れている最中
        self.radio_on = False    # 最後に分かっていた無線機の電源の状態（接続とは別。ボタンの表示に使う）
        self.off_radio, self.off_temp = None, False  # 電源を切っている最中に使うポート
        self.powering_off = False  # 電源を切っている最中
        self.power_off_sent = 0    # そのとき PS0; を送った回数
        self.no_answer = 0       # 読み直しで、続けて返事が無かった回数
        self.name_lbl = self.tw(ttk.Label(top, font=FONT_TITLE), "app_name")
        self.name_lbl.grid(row=0, column=1, sticky="w")
        self.closing = False     # 閉じるために電源を切っている最中
        self.lang_btn = self.tw(ttk.Button(top, width=10, command=self.toggle_lang), "lang_btn")
        self.lang_btn.grid(row=0, column=2, sticky="e")

        # 左の列（v2.8.0）: 上から 接続・CW と送信パワー・フィルター・送信オフセット。右の列は全部、周波数。
        # 左は 1 つの枠にまとめて上から詰める（右の高さに引っぱられて、間に余白ができないように）
        for c in (0, 1):  # 左右の列を同じ幅にする（v2.8.2 ユーザーの希望）
            self.columnconfigure(c, weight=1, uniform="half")
        left = ttk.Frame(self)
        left.grid(row=1, column=0, sticky="nsew")
        left.columnconfigure(0, weight=1)

        # 接続
        f1 = self.tw(ttk.LabelFrame(left), "f_conn")
        f1.grid(row=0, column=0, sticky="ew", **pad)
        f1.columnconfigure(1, weight=1)
        self.tw(ttk.Label(f1, font=FONT_ITEM), "com_port").grid(row=0, column=0, sticky="w", **pad)
        self.port_var = tk.StringVar()
        self.port_box = ttk.Combobox(f1, textvariable=self.port_var, width=34, state="readonly")
        self.port_box.grid(row=0, column=1, sticky="ew", **pad)
        self.port_box.bind("<<ComboboxSelected>>", lambda e: self.port_chosen())
        self.tw(ttk.Button(f1, width=10, command=self.refresh_ports), "refresh").grid(row=0, column=2, **pad)
        self.tw(ttk.Label(f1, font=FONT_ITEM), "baud").grid(row=1, column=0, sticky="w", **pad)
        self.baud_var = tk.StringVar(value=str(self.settings.get("baud", 38400)))
        ttk.Combobox(f1, textvariable=self.baud_var, values=[str(b) for b in BAUDS],
                     width=8, state="readonly").grid(row=1, column=1, sticky="w", **pad)
        self.conn_btn = ttk.Button(f1, width=10, command=self.toggle_connect)
        self.conn_btn.grid(row=1, column=2, **pad)
        # 中継（仮想 COM。CTESTWIN などのログソフトをこのソフト経由で無線機につなぐ）
        self.relay_on_var = tk.BooleanVar(value=bool(self.settings.get("relay_on", False)))
        self.tw(ttk.Checkbutton(f1, variable=self.relay_on_var, command=self.relay_changed),
                "relay").grid(row=2, column=0, sticky="w", **pad)
        self.relay_port_var = tk.StringVar()
        self.relay_box = ttk.Combobox(f1, textvariable=self.relay_port_var, width=34, state="readonly")
        self.relay_box.grid(row=2, column=1, sticky="ew", **pad)
        self.relay_box.bind("<<ComboboxSelected>>", lambda e: self.relay_port_selected())
        self.relay_lbl = ttk.Label(f1, text="", width=9)
        self.relay_lbl.grid(row=2, column=2, **pad)
        self.tw(ttk.Label(f1, foreground="#666"), "relay_hint").grid(row=3, column=0, columnspan=3,
                                                                    sticky="w", padx=8)

        # ずらす量
        f2 = self.tw(ttk.LabelFrame(left), "f_offset")
        f2.grid(row=3, column=0, sticky="ew", **pad)
        self.x10_var = tk.BooleanVar(value=bool(self.settings.get("x10", False)))
        self.off_var = tk.IntVar(value=0)   # スライダーの位置
        self.offset_hz = 0                  # 本当のずらす量（無線機で 10 Hz 単位に変えたときなど、スライダーの目盛りと違うことがある）
        self.off_lbl = ttk.Label(f2, text="", font=FONT_VALUE, width=9)
        self.off_lbl.grid(row=0, column=0, sticky="w", **pad)
        # TX CLAR の ON/OFF。起動したときは OFF・0 Hz（無線機の電源を入れたときと同じ。v2.4.0）
        self.clar_var = tk.BooleanVar(value=False)
        # A・B それぞれの TX CLAR（ON/OFF と量）と、OFF にする前の量を設定ファイルに保存しておき、
        # 次に接続したときに戻す（無線機の電源を切っても残る。v2.4.0 ユーザーが選んだ「案 1」）
        self.saved_clar, self.vfo_prev = self.load_vfo_clar()
        self.tw(ttk.Checkbutton(f2, variable=self.clar_var, command=self.clar_toggled),
                "clar_chk").grid(row=0, column=1, sticky="w", padx=(16, 0))
        self.tw(ttk.Checkbutton(f2, variable=self.x10_var, command=self.toggle_x10),
                "x10").grid(row=0, column=2, sticky="w", padx=(24, 0))
        self.scale = tk.Scale(f2, variable=self.off_var, orient="horizontal", length=400,
                              showvalue=False, command=lambda v: self.slider_moved())
        self.scale.grid(row=1, column=0, columnspan=3, sticky="ew", padx=8)
        f2.columnconfigure(2, weight=1)
        self.dragging = set()   # 今、人が動かしているスライダー
        self.slide = {}         # そのスライダーの {"start": 触る前の値, "moved": 動かしたか, "key": キーボードか}
        self.bind_slider(self.scale, self.off_var, "OFF", self.slider_released)
        self.set_scale_range()
        # 起動したときは 0 Hz（無線機は電源を切るとずれを忘れて 0 になるので、それに合わせる。v2.4.0）
        self.set_offset_value(0)

        self.tw(ttk.Label(f2, foreground="#666", wraplength=440), "offset_hint").grid(
            row=2, column=0, columnspan=3, sticky="w", padx=8, pady=(0, 4))

        # 状態
        # 右の列（v2.8.2）: 上が周波数、下がバンド・モード。下の枠は、左の下の送信オフセットと高さをそろえる
        right = ttk.Frame(self)
        right.grid(row=1, column=1, sticky="nsew")
        right.rowconfigure(0, weight=1)
        right.columnconfigure(0, weight=1)
        f3 = self.tw(ttk.LabelFrame(right), "f_status")
        f3.grid(row=0, column=0, sticky="nsew", **pad)
        f3.rowconfigure(0, weight=1)
        f3.columnconfigure(1, weight=1)
        lf = ttk.Frame(f3)
        lf.grid(row=0, column=0, sticky="w")
        self.tw(ttk.Label(lf, font=FONT_ITEM), "rx").grid(row=0, column=0, sticky="w", padx=8, pady=(8, 0))
        self.rx_lbl = ttk.Label(lf, text="---", width=13, font=FONT_FREQ)
        self.rx_lbl.grid(row=1, column=0, sticky="w", padx=8)
        # 受信の数字をクリックすると、その場が入力欄になる（v2.6.0。POTA のスポットなどからコピーした周波数を貼り付けるため）
        self.rx_lbl.bind("<Button-1>", lambda e: self.freq_edit_open())
        self.freq_entry = tk.Entry(lf, font=FONT_FREQ, width=11)
        self.freq_entry.bind("<Return>", lambda e: self.freq_edit_done())
        self.freq_entry.bind("<KP_Enter>", lambda e: self.freq_edit_done())
        self.freq_entry.bind("<Escape>", lambda e: self.freq_edit_close())
        # 右クリックの「貼り付け」（v2.8.1）。入力欄でも、開く前の受信の数字の上でも使える
        self.freq_menu = tk.Menu(self, tearoff=False)
        self.freq_menu.add_command(command=self.freq_paste)
        for w in (self.rx_lbl, self.freq_entry):
            w.bind("<Button-3>", self.freq_menu_open)
        self.freq_editing = False
        self.tw(ttk.Label(lf, font=FONT_ITEM), "tx").grid(row=3, column=0, sticky="w", padx=8, pady=(28, 0))
        self.tx_lbl = ttk.Label(lf, text="---", width=13, font=FONT_FREQ)
        self.tx_lbl.grid(row=4, column=0, sticky="w", padx=8)
        self.txd_lbl = ttk.Label(lf, text="", font=FONT_ITEM)
        self.txd_lbl.grid(row=5, column=0, sticky="w", padx=8)

        kf = ttk.Frame(f3)
        kf.grid(row=0, column=1, padx=(0, 8), pady=(8, 0))
        self.knob = Knob(kf, size=KNOB_SIZE, on_step=self.on_knob, on_release=self.knob_released)
        self.knob.pack()
        # 1目盛りとホイール反転は、横幅を縮めるため、つまみの下ではなく欄の幅いっぱいの 1 行に置く（v2.8.3）
        sf = ttk.Frame(f3)
        sf.grid(row=1, column=0, columnspan=2, sticky="ew", padx=8, pady=(4, 8))
        self.tw(ttk.Label(sf, font=FONT_ITEM), "step").pack(side="left")
        self.tune_step_var = tk.IntVar(value=int(self.settings.get("tune_step", 10)))
        for v, t in ((1, "1 Hz"), (10, "10 Hz"), (100, "100 Hz"), (1000, "1 kHz")):
            # 押すと、今の周波数をその単位で四捨五入する（例: 100 Hz → x.xxx.880 が x.xxx.900）
            ttk.Radiobutton(sf, text=t, value=v, variable=self.tune_step_var,
                            command=self.round_freq).pack(side="left", padx=2)
        self.wheel_rev_var = tk.BooleanVar(value=bool(self.settings.get("wheel_reverse", False)))
        self.knob.reverse = self.wheel_rev_var.get()
        self.tw(ttk.Checkbutton(sf, variable=self.wheel_rev_var, command=self.wheel_rev_toggled),
                "wheel_rev").pack(side="right")

        self.clar_lbl = ttk.Label(f3, text="CLAR ---")
        self.clar_lbl.grid(row=2, column=0, columnspan=2, sticky="w", **pad)

        # バンドのボタン（v2.5.0）。無線機の BAND キーと同じで、そのバンドで最後に使った周波数・モードになる
        f6 = self.tw(ttk.LabelFrame(right), "f_band")
        f6.grid(row=1, column=0, sticky="nsew", **pad)
        f6.rowconfigure(0, weight=1)
        f6.columnconfigure(0, weight=1)
        bf = ttk.Frame(f6)
        bf.grid(row=0, column=0, sticky="ew", padx=8, pady=6)
        bf.columnconfigure(1, weight=1)
        self.tw(ttk.Label(bf, font=FONT_ITEM), "band").grid(row=0, column=0, sticky="w", padx=(0, 4))
        bb = ttk.Frame(bf)
        bb.grid(row=0, column=1, sticky="ew")
        self.band_btns = {}
        for name, code, _, _ in BANDS:
            b = tk.Button(bb, text=name, width=3, font=FONT_ITEM,
                          command=lambda n=name, c=code: self.send_change(f"BS{c};", "m_band", v=n))
            b.pack(side="left", padx=(0, 1), fill="x", expand=True)
            self.band_btns[name] = b
        # モードのボタンと今のモード（v2.7.0）。バンドを変えるとモードも変わることがあるので、バンドのすぐ下（ユーザーと決めた）。
        # つないだだけでは切り替えない（ユーザーの希望）
        self.tw(ttk.Label(bf, font=FONT_ITEM), "mode").grid(row=1, column=0, sticky="w", padx=(0, 4), pady=(8, 0))
        mb = ttk.Frame(bf)
        mb.grid(row=1, column=1, sticky="w", pady=(8, 0))
        self.mode_btns = {}
        for name, cmd in CW_MODES:
            b = tk.Button(mb, text=name, width=6, font=FONT_ITEM,
                          command=lambda n=name, c=cmd: self.send_change(c, "m_mode", v=n))
            b.pack(side="left", padx=(0, 1))
            self.mode_btns[name] = b
        self.mode_lbl = ttk.Label(mb, text="", font=FONT_ITEM)
        self.mode_lbl.pack(side="left", padx=10)

        # つまみで回している周波数（無線機へ送るまでの間の値）
        self.last_st = None
        self.last_restore = 0.0
        self.last_freq_change = 0.0  # このソフトやログソフトが周波数を変えた時刻
        self.last_vfo = None         # 前に読んだときの VFO（"A"/"B"）。変わったら A/B ボタンが押された
        self.vfo_stale = False       # つまみを回している間に A/B が切り替わり、まだ新しい VFO を読んでいない
        self.vfo_offset = {}         # VFO ごとに覚えている TX CLAR の ON/OFF と送信のずれ（Hz）。{"A": (True, 50), "B": (False, 0)}
        self.suspect_vfo = set()     # 切り替わりの最中に CF が効いたかもしれない VFO（読んだら覚えた値に戻す）
        self.last_cf_write = 0.0     # 周波数・ずれ（FA/FB/CF）を最後に送った時刻
        self.poll_count = 0
        self.tune_target = None
        self.tune_job = None
        self.last_tune = 0.0
        # 今の「1目盛り」を選んだときの周波数（このソフトが最後に知っている、自分で合わせた周波数）。
        # つまみを回し始めるとき、無線機の周波数がこれと違っていたら（本体のダイヤルやログソフトで変えた）、
        # その時の周波数で「1目盛り」を選び直す（v2.2.0。接続時に選んだ目盛りが合わなくなる不具合の報告から）。
        # 「1目盛り」のボタンを自分で押したら、次に外で周波数が変わるまではそのまま。
        self.step_freq = None

        # CW・送信パワー（左下）。キーヤーの横に CW スピード、ブレークインの横に RF パワー。
        f4 = self.tw(ttk.LabelFrame(left), "f_cw")
        f4.grid(row=1, column=0, sticky="ew", **pad)
        self.toggles = {}

        def toggle_row(row, code, name):
            self.tw(ttk.Label(f4, font=FONT_ITEM), name).grid(row=row, column=0, rowspan=2, sticky="w", padx=(8, 2), pady=(4, 0))
            b = tk.Button(f4, text="---", width=5, font=FONT_ITEM, command=lambda: self.toggle_switch(code))
            b.grid(row=row, column=1, rowspan=2, sticky="w", padx=4, pady=(4, 0))
            self.toggles[code] = {"btn": b, "on": None}

        toggle_row(0, "KR", "keyer")
        self.wpm_var = tk.IntVar(value=WPM_MIN)
        self.wpm_known = False  # 無線機から読めたか（読めるまでは --- と出す）
        self.wpm_lbl = ttk.Label(f4, font=FONT_ITEM)
        self.wpm_lbl.grid(row=0, column=2, sticky="w", padx=8, pady=(4, 0))
        self.wpm_scale = self.make_scale(f4, self.wpm_var, WPM_MIN, WPM_MAX, 1, "KS", self.update_wpm_label)
        self.wpm_scale.grid(row=1, column=2, sticky="ew", padx=8)
        f4.columnconfigure(2, weight=1)

        ttk.Separator(f4).grid(row=2, column=0, columnspan=3, sticky="ew", padx=8, pady=(6, 4))

        toggle_row(3, "BI", "bkin")
        self.pwr_var = tk.IntVar(value=PWR_MIN)
        self.pwr_known = False
        self.pwr_lbl = ttk.Label(f4, font=FONT_ITEM)
        self.pwr_lbl.grid(row=3, column=2, sticky="w", padx=8, pady=(4, 0))
        self.pwr_scale = self.make_scale(f4, self.pwr_var, PWR_MIN, PWR_MAX, 1, "PC", self.update_pwr_label)
        self.pwr_scale.grid(row=4, column=2, sticky="ew", padx=8)
        pf = ttk.Frame(f4)
        pf.grid(row=5, column=2, sticky="ew", padx=8, pady=(2, 5))
        self.pwr_btns = []
        for w in PWR_PRESETS:
            b = ttk.Button(pf, text=f"{w}W", width=5, command=lambda w=w: self.set_power(w))
            b.pack(side="left", padx=1, fill="x", expand=True)
            self.pwr_btns.append(b)

        # フィルター（左下、④ の下）
        f5 = self.tw(ttk.LabelFrame(left), "f_filter")
        f5.grid(row=2, column=0, sticky="ew", **pad)
        self.tw(ttk.Label(f5, font=FONT_ITEM), "roofing").grid(row=0, column=0, sticky="w", padx=8, pady=(4, 0))
        rf = ttk.Frame(f5)
        rf.grid(row=0, column=1, sticky="w", padx=4, pady=(4, 0))
        self.roof_var = tk.StringVar(value="")
        self.roof_btns = []
        for code, text in ROOFING:
            b = ttk.Radiobutton(rf, text=text, value=code, variable=self.roof_var,
                                command=self.set_roofing)
            b.pack(side="left", padx=3)
            self.roof_btns.append(b)
        self.width_var = tk.IntVar(value=1)
        self.width_lbl = ttk.Label(f5, font=FONT_ITEM)
        self.width_lbl.grid(row=1, column=0, columnspan=2, sticky="w", padx=8, pady=(4, 0))
        wf = ttk.Frame(f5)
        wf.grid(row=2, column=0, columnspan=2, sticky="ew", padx=8, pady=(0, 4))
        f5.columnconfigure(1, weight=1)
        wf.columnconfigure(1, weight=1)
        self.width_scale = self.make_scale(wf, self.width_var, 1, 23, 1, "SH", self.update_width_label)
        self.width_scale.config(length=400)
        self.width_scale.grid(row=0, column=0, columnspan=2, sticky="ew")
        # スライダーの両端の値（ルーフィングに合わせて変わる）
        self.width_min_lbl = ttk.Label(wf, text="", foreground="#666")
        self.width_min_lbl.grid(row=1, column=0, sticky="w")
        self.width_max_lbl = ttk.Label(wf, text="", foreground="#666")
        self.width_max_lbl.grid(row=1, column=1, sticky="e")
        self.width_table = None  # 今のモードで使える幅の表（Hz のリスト）
        self.width_top = 0       # スライダーの右端（表の何番目まで使うか。ルーフィングで決まる）
        self.width_default = False  # 無線機が「標準の幅」（SH の答えが 0）のとき

        self.msg_var = tk.StringVar(value="")
        ttk.Label(self, textvariable=self.msg_var, foreground="#555",
                  wraplength=900).grid(row=2, column=0, columnspan=2, sticky="w", **pad)

        self.update_idletasks()
        right.rowconfigure(1, minsize=f2.winfo_reqheight() + 2 * pad["pady"])  # 左の送信オフセットと同じ高さ

        self.relay_ser = None
        self.relay_buf = ""
        self.relay_job = None

        self.refresh_ports()
        self.set_connected(False)
        self.refresh_texts()
        self.protocol("WM_DELETE_WINDOW", self.on_close)

    # ---------------- 言語（日本語・英語）
    def t(self, key, **kw):
        """今の言語の文字を返す。kw の値が '@キー' なら、それも訳す（例: name='@keyer'）。"""
        ja, en = TEXTS[key]
        s = en if self.lang == "en" else ja
        if not kw:
            return s
        kw = {k: (self.t(v[1:]) if isinstance(v, str) and v.startswith("@") else v) for k, v in kw.items()}
        return s.format(**kw)

    def tw(self, widget, key):
        """部品に文字を付け、言語を切り替えたときに書きかえる一覧に入れる。"""
        self.i18n.append((widget, key))
        widget.config(text=self.t(key))
        return widget

    def say(self, key, **kw):
        """画面の一番下にお知らせを出す（言語を切り替えたら訳し直せるように覚えておく）。"""
        self.last_msg = (key, kw)
        self.msg_var.set(self.t(key, **kw))

    def set_relay_state(self, key, color=""):
        self.relay_state = (key, color)
        self.relay_lbl.config(text=self.t(key) if key else "", foreground=color)

    def toggle_lang(self):
        self.lang = "en" if self.lang == "ja" else "ja"
        self.refresh_texts()
        self.save_settings()

    def refresh_texts(self):
        self.title(f"{self.t('app_name')}  v{VERSION}")
        for widget, key in self.i18n:
            widget.config(text=self.t(key))
        self.conn_btn.config(text=self.t("disconnect" if self.radio else "connect"))
        self.update_power_btn()
        self.set_relay_state(*self.relay_state)
        self.fill_ports()
        self.update_wpm_label()
        self.update_pwr_label()
        self.update_width_label()
        self.show_status(self.last_st, keep=True)
        key, kw = self.last_msg
        self.say(key, **kw)

    def update_wpm_label(self):
        v = self.wpm_var.get() if self.wpm_known else "---"
        self.wpm_lbl.config(text=self.t("wpm", v=v))

    def update_pwr_label(self):
        v = self.pwr_var.get() if self.pwr_known else "---"
        self.pwr_lbl.config(text=self.t("pwr", v=v))

    # 設定の保存
    def load_settings(self):
        for path in (SETTINGS_PATH, OLD_SETTINGS_PATH):  # 新しい名前が無ければ v1.x の設定を引き継ぐ
            try:
                with open(path, encoding="utf-8") as f:
                    data = json.load(f)
                if isinstance(data, dict):
                    return clean_settings(data)
            except Exception:
                pass
        return {}

    def save_settings(self):
        # ポートは画面の値ではなく、人が選んだ（つないだ）ものを書く。無いときに代わりに出した別のポートで上書きしない（v2.4.1）
        data = {"port": self.settings.get("port", ""), "baud": int(self.baud_var.get()),
                "x10": bool(self.x10_var.get()), "wheel_reverse": bool(self.wheel_rev_var.get()),
                "vfo_clar": {v: list(x) for v, x in self.saved_clar.items()}, "vfo_prev": dict(self.vfo_prev),
                "tune_step": int(self.tune_step_var.get()),
                "relay_on": bool(self.relay_on_var.get()),
                "relay_port": self.settings.get("relay_port", ""),
                **({"rigctld_tcp": self.settings["rigctld_tcp"]} if self.settings.get("rigctld_tcp") else {}),
                "lang": self.lang}
        try:
            with open(SETTINGS_PATH, "w", encoding="utf-8") as f:
                json.dump(data, f, ensure_ascii=False)
        except Exception:
            pass

    def keep_port(self, key, var):
        """人が選んだ（つないだ）COM ポートを覚える。「更新」や次の起動では、これを選ぶ。"""
        self.settings[key] = var.get().split(" ")[0]

    def set_rigctld_tcp(self, n):
        global RIGCTLD_ADDR
        RIGCTLD_ADDR = ("127.0.0.1", n)
        self.settings["rigctld_tcp"] = n

    def rigctld_items(self):
        """一覧に出す rigctld（v2.11.0）: 動いている FTDX10 用のものと、選んである番号。最後は番号を入れる項目"""
        run = sorted({r["tcp"] for r in self.rigctlds if r["model"] in (None, RIGCTLD_MODEL)})
        nums = list(run)
        if RIGCTLD_ADDR[1] not in run and (not run or self.settings.get("port") == RIGCTLD):
            nums.append(RIGCTLD_ADDR[1])
        return [f"{RIGCTLD} {n}" + ("  " + self.t("rigctld_running") if n in run else "") for n in nums] + [self.t("rigctld_enter")]

    def port_chosen(self):
        sel = self.port_var.get()
        if sel == self.t("rigctld_enter"):
            n = simpledialog.askinteger(self.t("app_name"), self.t("q_rigctld_tcp"), parent=self,
                                        initialvalue=RIGCTLD_ADDR[1], minvalue=1, maxvalue=65535)
            if n:
                self.set_rigctld_tcp(n)
                self.settings["port"] = RIGCTLD
                self.save_settings()
            self.fill_ports()   # 取り消したら、前の選び方に戻る
            return
        if sel.startswith(RIGCTLD + " "):
            self.set_rigctld_tcp(int(sel.split(" ")[1]))
        self.keep_port("port", self.port_var)

    def refresh_ports(self):
        self.ports = list_serial_ports()
        self.fill_ports()
        box = self.rigctld_search = {}   # 動いている rigctld は別の糸で調べる（約 1 秒かかる）
        threading.Thread(target=lambda: box.update(found=find_rigctlds()), daemon=True).start()
        self.after(100, lambda: self.rigctld_found(box))

    def rigctld_found(self, box):
        if box is not self.rigctld_search:   # もう一度「更新」が押された
            return
        if "found" not in box:
            self.after(100, lambda: self.rigctld_found(box))
            return
        self.rigctlds = box["found"]
        self.fill_ports()

    def fill_ports(self):
        items = self.ports
        # rigctld は、人が選んだときだけ使う（COM ポートが無いときの代わりにはしない）
        with_rigctld = items + self.rigctld_items()
        self.port_box["values"] = with_rigctld
        saved = self.settings.get("port")
        want = [RIGCTLD, str(RIGCTLD_ADDR[1])] if saved == RIGCTLD else [saved]
        pick = next((i for i in with_rigctld if i.split(" ")[:len(want)] == want), None)
        if pick is None and items:
            pick = items[0]
        self.port_var.set(pick or "")
        # 中継用: com0com の仮想 COM を先頭にする
        relay_items = sorted(items, key=lambda i: 0 if "com0com" in i.lower() else 1)
        self.relay_box["values"] = relay_items
        saved = self.settings.get("relay_port")
        pick = next((i for i in relay_items if i.split(" ")[0] == saved), None)
        if pick is None:
            pick = next((i for i in relay_items if "com0com" in i.lower()), "")
        self.relay_port_var.set(pick)

    def set_connected(self, ok):
        st = "normal" if ok else "disabled"
        for b in [*self.roof_btns, *self.mode_btns.values(), *self.band_btns.values()]:
            b.config(state=st)
        self.width_scale.config(state=st if (ok and self.width_table) else "disabled")
        for t in self.toggles.values():
            t["btn"].config(state=st)
        self.wpm_scale.config(state=st)
        self.pwr_scale.config(state=st)
        for b in self.pwr_btns:
            b.config(state=st)
        self.rx_lbl.config(cursor="xterm" if ok else "")
        if not ok:
            self.freq_edit_close()
        self.conn_btn.config(text=self.t("disconnect" if ok else "connect"))
        self.update_power_btn()

    # ---------------- 電源（CAT の PS コマンド）
    # ボタンの表示は「つながっているか」ではなく、最後に分かっていた電源の状態（radio_on）で決める。
    # 切断しただけなら電源は入ったままなので「電源を切る」のまま。切断中は無線機を見ていられないので、
    # 表示は実際と食い違うことがある（切断中に本体のスイッチで切ったなど）。そこで、押した瞬間に ID; で
    # 本当の状態を確かめてから動く（切断中は、その間だけポートを開く）。
    def update_power_btn(self):
        if self.powering_off:
            self.power_btn.config(text=self.t("power_off_busy"), state="disabled", bg="#d0d0d0", fg="black")
        elif self.power_busy:
            self.power_btn.config(text=self.t("power_busy"), state="disabled", bg="#d0d0d0", fg="black")
        elif self.radio_on:  # 電源が入っている: 緑（キーヤーの ON と同じ色）
            self.power_btn.config(text=self.t("power_off"), state="normal", bg="#2e7d32", fg="white",
                                  activebackground="#1b5e20", activeforeground="white")
        else:                # 切れている: 灰色（キーヤーの OFF と同じ色）
            self.power_btn.config(text=self.t("power_on"), state="normal", bg="#d0d0d0", fg="black",
                                  activebackground="#bdbdbd", activeforeground="black")

    def set_radio_on(self, on):
        self.radio_on = bool(on)
        self.update_power_btn()

    def power_pressed(self):
        if self.power_busy or self.powering_off:
            return
        if self.radio:  # つながっている = 電源は入っている
            self.power_off(self.radio, temp=False)
            return
        # 切断中: ポートを開いて、本当に電源が入っているか確かめる
        port = self.port_var.get().split(" ")[0]
        if not port:
            messagebox.showwarning(self.t("app_name"), self.t("e_noport"))
            return
        if port == RIGCTLD and not self.radio_on:
            self.power_on_rigctld(port)
            return
        r = None
        try:
            r = Radio.open(port, int(self.baud_var.get()))
            alive = r.ser.ask_alive() if isinstance(r.ser, RigctldPort) else r.identify().startswith("ID")
        except Exception as e:
            if r:
                r.close()
            self.say("m_port_open_fail", port=port, e=e)
            messagebox.showerror(self.t("app_name"), self.t("m_port_open_fail", port=port, e=e))
            return
        if self.radio_on:          # 表示は「電源を切る」
            if alive:
                self.power_off(r, temp=True)
            else:
                r.close()
                self.set_radio_on(False)
                self.say("m_already_off")
        else:                      # 表示は「電源を入れる」
            if alive:
                # すでに入っていたら、そのまま接続する（ユーザーの希望。起動のたびに「接続」も押す手間をなくす）
                r.close()
                self.set_radio_on(True)
                if self.connect():
                    self.say("m_already_on")
            else:
                self.power_on(r, port)

    def power_on_rigctld(self, port):
        """rigctld 経由で電源を入れる（v2.11.0）。切れていると確かめてから rigctld をいったん閉じ、COM ポートに直接送る。
        rigctld の起動の命令が分からないときは、rigctld に頼む（遅い）。時間がかかるので別の糸で行う"""
        self.power_busy = True
        self.update_power_btn()
        self.conn_btn.config(state="disabled")
        self.say("m_powering_on", port=port)
        state = {}

        def job():
            r = None
            try:
                r = Radio.open(RIGCTLD, 0, timeout=RIGCTLD_OFF_CHECK_S)
                if r.ser.ask_alive():
                    state["end"] = "already"
                    return
                info = next((i for i in find_rigctlds() if i["tcp"] == RIGCTLD_ADDR[1] and i["com"]), None)
                if info:
                    state["say"] = ("m_rigctld_restart", {})
                    try:
                        r.close()
                        power_on_direct(info, state)
                        state["end"] = "on"
                        return
                    except OSError:   # 閉じられない（管理者で動いているなど）
                        r = Radio.open(RIGCTLD, 0)
                r.send(CMD_POWER_ON)
                end = time.monotonic() + RIGCTLD_POWER_ASK_S
                while r.ser.power_state() is None and time.monotonic() < end:
                    time.sleep(0.2)
                state["end"] = "on"
            except Exception as e:
                state["error"], state["end"] = e, "fail"
            finally:
                if r:
                    r.close()
        threading.Thread(target=job, daemon=True).start()
        self.power_on_poll(port, state)

    def power_on_poll(self, port, state):
        if "say" in state:
            key, kw = state.pop("say")
            self.say(key, **kw)
        end = state.get("end")
        if not end:
            self.after(100, lambda: self.power_on_poll(port, state))
        elif end == "on":
            self.power_start = time.monotonic()
            self.power_try_connect()
        else:
            self.power_done()
            if end == "already":
                self.set_radio_on(True)
                if self.connect():
                    self.say("m_already_on")
            else:
                info = str(state["error"])
                self.say("m_conn_fail")
                messagebox.showerror(self.t("app_name"), self.t("e_rigctld_fail", addr="{}:{}".format(*RIGCTLD_ADDR), info=info))

    def power_off(self, r, temp, confirm=True):
        """r に PS0; を送って電源を切る。temp は、このためだけに開いたポート（切断中）かどうか。"""
        # 押しまちがいで切れないように、確かめてから（閉じるときは、もう聞いてあるので聞かない）
        if confirm and not messagebox.askyesno(self.t("app_name"), self.t("q_power_off")):
            if temp:
                r.close()
            return
        # 1 回送っただけでは切れないことがあった（ユーザー報告）ので、切れたか確かめ、切れていなければ送り直す
        self.off_radio, self.off_temp = r, temp
        self.powering_off = True
        self.power_off_sent = 0
        self.update_power_btn()
        self.conn_btn.config(state="disabled")
        self.say("m_powering_off")
        self.power_off_send()

    def power_off_send(self):
        try:
            self.off_radio.send(CMD_POWER_OFF)
        except Exception as e:
            self.power_off_end("m_lost", e=e)
            return
        self.power_off_sent += 1
        self.after(POWER_OFF_CHECK_MS, self.power_off_check)

    def power_off_check(self):
        """PS0; を送って少し待った後。ID; に答えなくなっていれば切れた。まだ答えるなら送り直す。"""
        if not self.off_temp and not self.radio:  # 待っている間に通信が切れた
            self.power_off_end(None)
            return
        try:
            alive = self.off_radio.identify().startswith("ID")
        except Exception as e:
            self.power_off_end("m_lost", e=e)
            return
        if not alive:
            self.radio_on = False
            self.power_off_end("m_power_off")
        elif self.power_off_sent >= POWER_OFF_TRIES:
            self.power_off_end("m_power_off_fail", keep=True, n=self.power_off_sent)
        else:
            self.power_off_send()

    def power_off_end(self, key, keep=False, **kw):
        """電源を切る流れの終わり。keep でなければ、つながっていたら切断する。key は一番下に出すお知らせ。"""
        self.powering_off = False
        self.conn_btn.config(state="normal")
        if self.off_temp:
            self.off_radio.close()
        self.off_radio = None
        if self.radio and not keep and key:
            self.disconnect(key, **kw)  # ボタンの表示もここで直る
        else:
            self.update_power_btn()
            if key:
                self.say(key, **kw)
        if self.closing:  # 閉じるために切っていた
            self.closing = False
            if not self.radio_on:
                self.finish_close()
            else:  # 切れなかった。閉じずに知らせる
                messagebox.showwarning(self.t("app_name"), self.t("e_close_power_off", msg=self.msg_var.get()))

    def power_on(self, r, port):
        """電源を入れる。r は開いてあるポート（ID; に答えなかった = 電源が切れている）。
        寝ている無線機はダミーの文字で起こしてから、1～2 秒の間に PS1; を送る決まり。
        電源が切れていると ID に答えないので「接続」は通らない。ポートに直接送り、立ち上がったら自動で接続する。"""
        self.power_busy = True
        self.update_power_btn()
        self.conn_btn.config(state="disabled")
        self.say("m_powering_on", port=port)
        try:
            r.send(CMD_POWER_ON)  # 1 回目は無線機を起こすためのダミー
        except Exception as e:
            r.close()
            self.power_done()
            self.say("m_port_open_fail", port=port, e=e)
            return
        self.after(POWER_WAKE_MS, lambda: self.power_on_send(r, port))

    def power_on_send(self, r, port):
        try:
            r.send(CMD_POWER_ON)  # 2 回目が本当の「電源を入れる」
        except Exception as e:
            r.close()
            self.power_done()
            self.say("m_port_open_fail", port=port, e=e)
            return
        self.power_start = time.monotonic()
        r.close()  # 立ち上がったら、いつもの「接続」で速さを探してつなぐ
        self.after(POWER_RETRY_MS, self.power_try_connect)

    def power_try_connect(self):
        waited = time.monotonic() - self.power_start
        self.say("m_power_wait", n=int(waited))
        port = self.port_var.get().split(" ")[0]
        # 返事が来る（立ち上がった）までは軽く確かめるだけ。来たら、いつもの接続をする
        if probe_radio(port, int(self.baud_var.get())) and self.connect(quiet=True):
            self.power_done()
            return
        if waited > (RIGCTLD_POWER_WAIT_S if port == RIGCTLD else POWER_WAIT_S):
            self.power_done()
            self.say("m_power_on_fail")
            messagebox.showerror(self.t("app_name"), self.t("m_power_on_fail"))
            return
        self.after(POWER_RETRY_MS, self.power_try_connect)

    def power_done(self):
        self.power_busy = False
        self.conn_btn.config(state="normal")
        self.update_power_btn()

    # ---------------- CW・送信パワー
    def make_scale(self, parent, var, lo, hi, step, code, on_move):
        def moved(_):
            self.slide_moved(code, var)
            on_move()

        s = tk.Scale(parent, variable=var, orient="horizontal", length=250, from_=lo, to=hi,
                     resolution=step, showvalue=False, tickinterval=0, command=moved)
        s.on_move = on_move
        self.bind_slider(s, var, code, lambda: self.scale_released(code))
        return s

    # スライダーは、値を実際に動かしたときだけ無線機に送る。触れただけ・Tab キーで移ってきただけでは送らない
    # （目盛りに合わない無線機の値 +35 Hz や、幅の「標準」が変わってしまうため。v2.4.1）
    def bind_slider(self, scale, var, code, on_done):
        scale.bind("<ButtonPress-1>", lambda e: self.slide_begin(code, var, False))
        scale.bind("<ButtonRelease-1>", lambda e: self.slide_end(code, var, False, on_done))
        scale.bind("<KeyPress>", lambda e: self.slide_begin(code, var, True))
        scale.bind("<KeyRelease>", lambda e: self.slide_end(code, var, True, on_done))
        scale.bind("<FocusOut>", lambda e: self.slide_end(code, var, True, on_done))

    def slide_begin(self, code, var, key):
        if code not in self.slide:  # キーを押し続けると何度も来る
            self.slide[code] = {"start": var.get(), "moved": False, "key": key}
            self.dragging.add(code)

    def slide_moved(self, code, var):
        """動かしている最中に呼ばれる。触る前の値から動いたことがあれば True。"""
        s = self.slide.get(code)
        if s and var.get() != s["start"]:
            s["moved"] = True
        return bool(s and s["moved"])

    def slide_end(self, code, var, key, on_done):
        s = self.slide.get(code)
        if not s or s["key"] != key:
            return
        moved = self.slide_moved(code, var)
        del self.slide[code]
        self.dragging.discard(code)
        if moved:
            on_done()

    def scale_released(self, code):
        if code == "KS":
            self.send_setting(f"KS{self.wpm_var.get():03d};", "m_wpm", v=self.wpm_var.get())
        elif code == "PC":
            self.send_setting(f"PC{self.pwr_var.get():03d};", "m_pwr", v=self.pwr_var.get())
        elif code == "SH":
            self.width_default = False
            if self.width_table:
                i = self.width_var.get()
                self.send_setting(cmd_set_width(i), "m_width", v=self.width_table[i - 1])

    # ---------------- フィルター
    def update_width_label(self):
        if self.width_default and self.width_table:
            self.width_lbl.config(text=self.t("width_default"))
        elif self.width_table:
            i = max(1, min(self.width_top, self.width_var.get()))
            self.width_lbl.config(text=self.t("width", v=self.width_table[i - 1]))
        else:
            self.width_lbl.config(text=self.t("width_none"))

    def set_width_range(self, mode, roof):
        """モードとルーフィングに合わせて、幅スライダーの範囲を決める。
        例: CW で 300 Hz のルーフィング → 左端 50 Hz・右端 300 Hz。"""
        table = width_table_for(mode)
        top = width_top_index(table, ROOF_HZ.get(roof, 12000)) if table else 0
        if table is self.width_table and top == self.width_top:
            return
        self.width_table, self.width_top = table, top
        if table:
            self.width_scale.config(from_=1, to=top, state="normal" if self.radio else "disabled")
            if self.width_var.get() > top:
                self.width_var.set(top)
            self.width_min_lbl.config(text=f"{table[0]} Hz")
            self.width_max_lbl.config(text=f"{table[top - 1]} Hz")
        else:
            self.width_scale.config(state="disabled")
            self.width_min_lbl.config(text="")
            self.width_max_lbl.config(text="")
        self.update_width_label()

    def set_roofing(self):
        code = self.roof_var.get()
        text = dict(ROOFING).get(code, "")
        if self.send_setting(f"RF0{code};", "m_roof", v=text):
            self.set_width_range(self.last_st["mode"] if self.last_st else None, code)

    def round_freq(self):
        """「1目盛り」を押したら、今の周波数をその単位で四捨五入して無線機に送る。"""
        self.save_settings()
        if not self.radio or not self.last_st or self.vfo_stale:  # A/B が変わった直後は、前の VFO の周波数を送らない
            return
        step = self.tune_step_var.get()
        base = self.tune_target if self.tune_target is not None else self.last_st["freq"]
        new = round_to_step(base, step)
        self.step_freq = new  # 自分で選んだ目盛りを優先する（外で周波数が変わるまで選び直さない）
        if new == base:
            return
        self.tune_target = new
        self.last_tune = time.monotonic()
        self.show_status(dict(self.last_st, freq=new), keep=True)
        if self.flush_tune():  # 送れなかったとき（通信が切れたなど）は、そのお知らせを上書きしない
            self.say("m_round", step=step, a=fmt_freq(base), b=fmt_freq(new))

    # 周波数の直接入力・貼り付け（v2.6.0）
    def freq_edit_open(self):
        if not self.radio or not self.last_st or self.powering_off:
            return
        self.freq_editing = True
        self.freq_entry.delete(0, "end")
        self.freq_entry.insert(0, fmt_freq(self.last_st["freq"]))
        self.freq_entry.place(in_=self.rx_lbl, x=-3, y=0, relheight=1.0, relwidth=1.0, width=6)
        self.freq_entry.lift()
        self.freq_entry.focus_set()
        self.freq_entry.select_range(0, "end")  # そのまま打つ・貼り付けると、今の数字と入れ替わる
        self.freq_entry.icursor("end")
        self.say("m_freq_edit")

    def freq_menu_open(self, e):
        if not self.freq_editing:
            self.freq_edit_open()
        if not self.freq_editing:  # つないでいない
            return
        try:
            self.clipboard_get()
            state = "normal"
        except tk.TclError:  # 空、または文字ではない（画像など）
            state = "disabled"
        self.freq_menu.entryconfig(0, label=self.t("paste"), state=state)
        try:
            self.freq_menu.tk_popup(e.x_root, e.y_root)
        finally:
            self.freq_menu.grab_release()

    def freq_paste(self):
        """入力欄の中身を、コピーした文字に入れ替える（決定は Enter）。"""
        try:
            text = self.clipboard_get().strip()
        except tk.TclError:
            return
        if not self.freq_editing:
            return
        self.freq_entry.delete(0, "end")
        self.freq_entry.insert(0, text)
        self.freq_entry.focus_set()

    def freq_edit_close(self):
        if not self.freq_editing:
            return
        self.freq_editing = False
        self.freq_entry.place_forget()
        self.focus_set()
        if self.last_msg[0] in ("m_freq_edit", "m_freq_bad"):  # 案内を残さない
            self.last_msg = ("blank", {})
            self.msg_var.set("")

    def freq_edit_done(self):
        """Enter: 読めたら、その周波数に移る（つまみと同じ送り方。モードは変えない）。だめなら入力欄を残す。"""
        hz = parse_freq(self.freq_entry.get())
        if hz is None:
            self.say("m_freq_bad")
            return
        if not self.radio or not self.last_st or self.vfo_stale:  # A/B が変わった直後は、新しい VFO を読むまで送らない
            return
        if self.tune_job is not None:
            self.after_cancel(self.tune_job)
            self.tune_job = None
        self.tune_target = hz
        self.last_tune = time.monotonic()
        if not self.flush_tune():
            return
        self.show_status(dict(self.last_st, freq=hz), keep=True)
        self.tune_step_var.set(step_for_freq(hz))  # 接続したときと同じように、周波数の下の桁に合わせる
        self.freq_edit_close()
        self.say("m_freq_set", v=fmt_freq(hz))

    def set_power(self, w):
        self.pwr_var.set(w)
        self.pwr_scale.on_move()
        self.scale_released("PC")

    def toggle_switch(self, code):
        t = self.toggles[code]
        new = not t["on"]
        name = "@keyer" if code == "KR" else "@bkin"
        if self.send_setting(f"{code}{int(new)};", "m_toggle", name=name, state="ON" if new else "OFF"):
            self.refresh_cw()

    def send_setting(self, cmd, key, **kw):
        if not self.radio:
            return False
        try:
            self.radio.send(cmd)
        except Exception as e:
            self.disconnect("m_lost", e=e)
            return False
        self.say(key, **kw)
        return True

    def send_change(self, cmd, key, **kw):
        """モード（CW-L・CW-U）・バンドのボタン。周波数が変わり、無線機がずれを 0 にすることがあるので、つまみと同じように
        ずれの値も続けて送り、外れていたら sync_tx_shift が戻す（v2.5.0）。"""
        if not self.radio or self.powering_off:
            return
        if self.tune_job is not None:  # つまみの送り残しを、新しいバンドに送らない
            self.after_cancel(self.tune_job)
            self.tune_job = None
        self.tune_target, self.last_tune = None, 0.0  # すぐ読み直せるように
        try:
            if self.radio.vfo_changed():
                self.vfo_stale = True  # A/B が変わった直後。前の VFO のずれを、新しい VFO に送らない（読んだとき、覚えた値に戻す）
                self.suspect_vfo.add(self.radio.vfo)
                self.radio.send(cmd)
            else:
                self.radio.send(cmd + self.offset_after_freq())
                self.last_cf_write = self.last_freq_change = time.monotonic()
                self.check_cf_vfo()
        except Exception as e:
            self.disconnect("m_lost", e=e)
            return
        self.say(key, **kw)
        self.refresh_soon()

    def mark_buttons(self, st):
        """今のモード・バンドのボタンを緑にする。"""
        band = band_of(st["freq"]) if st else None
        mode = st["mode"] if st else None
        for b, on in [*((b, name == mode) for name, b in self.mode_btns.items()),
                      *((b, name == band) for name, b in self.band_btns.items())]:
            b.config(bg="#2e7d32" if on else "SystemButtonFace", fg="white" if on else "black")

    def show_toggle(self, code, on):
        t = self.toggles[code]
        t["on"] = on
        if on is None:
            t["btn"].config(text="---", bg="SystemButtonFace", fg="black")
        elif on:
            t["btn"].config(text="ON", bg="#2e7d32", fg="white")
        else:
            t["btn"].config(text="OFF", bg="#d0d0d0", fg="black")

    def refresh_cw(self):
        """キーヤー・ブレークイン・CW スピード・パワーを無線機から読んで表示する。"""
        r = self.radio
        if not r:
            return
        for code in ("KR", "BI"):
            v = r.read_value(code)
            self.show_toggle(code, None if v is None else v == "1")
        for code, var, scale in (("KS", self.wpm_var, self.wpm_scale), ("PC", self.pwr_var, self.pwr_scale)):
            if code in self.dragging:  # 動かしている最中は上書きしない
                continue
            v = r.read_int(code)
            if v is not None:
                var.set(v)
                if code == "KS":
                    self.wpm_known = True
                else:
                    self.pwr_known = True
                scale.on_move()
        # フィルター
        roof = r.read_value("RF0")
        if roof:
            self.roof_var.set(ROOFING_ANSWER.get(roof.upper(), ""))
        self.set_width_range(self.last_st["mode"] if self.last_st else None, self.roof_var.get())
        if self.width_table and "SH" not in self.dragging:
            v = r.read_value("SH0")  # 答え 'SH00xx;' → '0xx'
            try:
                i = int(v) if v is not None else 0
            except ValueError:
                i = 0
            if i >= 1:
                # 無線機の幅がルーフィングより広いとき（本体のつまみを速く回したときなど）は、
                # スライダーを右端（ルーフィングに合わせた一番広い幅）に置く
                self.width_default = False
                self.width_var.set(min(i, self.width_top))
                self.update_width_label()
            elif i == 0:
                self.width_default = True
                self.update_width_label()

    # ---------------- 中継（仮想 COM）
    def relay_port_selected(self):
        self.keep_port("relay_port", self.relay_port_var)
        self.relay_changed()

    def relay_changed(self):
        if self.relay_on_var.get():
            self.keep_port("relay_port", self.relay_port_var)
        self.save_settings()
        self.stop_relay()
        if self.radio and self.relay_on_var.get():
            self.start_relay()

    def start_relay(self):
        port = self.relay_port_var.get().split(" ")[0]
        radio_port = self.port_var.get().split(" ")[0]
        if not port:
            self.say("m_relay_noport")
            return
        if port == radio_port:
            self.say("m_relay_same")
            return
        try:
            s = serial.Serial()
            # com0com の名前（CNCA0 など）は '\\.\' を付けないと開けない
            s.port = port if port.upper().startswith("COM") else "\\\\.\\" + port
            s.baudrate = int(self.baud_var.get())
            s.timeout = 0
            s.write_timeout = 1
            s.open()
        except Exception as e:
            self.set_relay_state("relay_failed", "#c62828")
            self.say("m_relay_open_fail", port=port, e=e)
            return
        self.relay_ser = s
        self.relay_buf = ""
        self.set_relay_state("relaying", "#2e7d32")
        self.say("m_relaying", port=port)
        self.relay_loop()

    def stop_relay(self):
        if self.relay_job:
            self.after_cancel(self.relay_job)
            self.relay_job = None
        if self.relay_ser:
            try:
                self.relay_ser.close()
            except Exception:
                pass
            self.relay_ser = None
        self.set_relay_state("")

    def relay_loop(self):
        self.relay_job = None
        if not self.relay_ser or not self.radio:
            return
        changed = False
        try:
            n = self.relay_ser.in_waiting
            if n:
                self.relay_buf += self.relay_ser.read(n).decode("ascii", "replace")
                cmds, self.relay_buf = split_cmds(self.relay_buf)
                self.relay_buf = self.relay_buf[-64:]  # ; が来ないごみは捨てる
                for cmd in cmds:
                    if not is_cat_cmd(cmd):
                        continue
                    if not is_read_cmd(cmd) and cmd[:2].upper() in FREQ_CHANGE_CODES:
                        # ログソフトが周波数を変えた: 無線機はずれの値を 0 にするので、ずれの値を同じ 1 回で送り直す
                        # （TX CLAR の ON は残るので送らない。v2.3.1）
                        changed = True
                        self.last_freq_change = time.monotonic()
                        try:
                            self.radio.send(cmd + self.offset_after_freq())
                            self.last_cf_write = time.monotonic()
                            self.check_cf_vfo()  # 送っている最中に A/B が押されていたら、あとで戻す
                        except Exception as e:
                            self.disconnect("m_lost", e=e)
                            return
                        continue
                    try:
                        ans = self.radio.relay(cmd)
                    except Exception as e:
                        self.disconnect("m_lost", e=e)
                        return
                    if ans:
                        self.relay_ser.write(ans.encode("ascii", "replace"))
                    elif not is_read_cmd(cmd):
                        changed = True
        except Exception as e:
            self.stop_relay()
            self.set_relay_state("relay_stopped", "#c62828")
            self.say("m_relay_stopped", e=e)
            return
        if changed:  # ログソフトが何か変えたら、早めに表示を読み直す
            self.refresh_soon()
        self.relay_job = self.after(RELAY_MS, self.relay_loop)

    def refresh_soon(self):
        if self.poll_job:
            self.after_cancel(self.poll_job)
        self.poll_job = self.after(150, self.poll)

    def toggle_connect(self):
        if self.radio:
            self.disconnect("m_disconnected")
            return
        self.connect()

    def connect(self, quiet=False):
        """無線機を探してつなぐ。quiet なら、つながらなくてもお知らせや窓を出さない（電源を入れた後の待ち用）。"""
        port = self.port_var.get().split(" ")[0]
        if not port:
            if not quiet:
                messagebox.showwarning(self.t("app_name"), self.t("e_noport"))
            return False
        if not quiet:
            self.say("m_connecting", port=port)
            self.update()
        r, baud, info = find_radio(port, int(self.baud_var.get()))
        if not r:
            if not quiet:
                self.say("m_conn_fail")
                messagebox.showerror(self.t("app_name"),
                                     self.t("e_rigctld_fail", addr="{}:{}".format(*RIGCTLD_ADDR), info=info) if port == RIGCTLD
                                     else self.t("e_conn_fail", port=port, info=info))
            return False
        self.radio = r
        self.keep_port("port", self.port_var)
        self.baud_var.set(str(baud))
        note = "" if info == "ID0761;" else self.t("note_not_ftdx10", info=info)
        if port == RIGCTLD:
            self.say("m_connected_rigctld", note=note)
        else:
            self.say("m_connected", port=port, baud=baud, note=note)
        self.save_settings()
        self.radio_on = True
        self.set_connected(True)
        # A・B を覚えている状態に戻す。最初に読んだとき、覚えた値と違えば戻す（poll の「あやしい VFO」の仕組みを使う）。
        # 使っていない方の VFO は、A/B ボタンで切り替えて初めて読んだときに戻す（CF は使っている VFO にしか効かないため）
        self.vfo_offset = {v: self.saved_clar.get(v, (False, 0)) for v in "AB"}
        self.suspect_vfo = {"A", "B"}
        self.poll()
        if not self.radio:  # 最初の読み取りで通信が切れた。中継を始めない（お知らせは disconnect が出している）
            return False
        # 今の周波数の一番下の 0 でない桁に合わせて「1目盛り」を選ぶ（例: 7.008.715 → 1 Hz、7.008.700 → 100 Hz）
        if self.last_st:
            self.tune_step_var.set(step_for_freq(self.last_st["freq"]))
            self.step_freq = self.last_st["freq"]
        if self.relay_on_var.get():
            self.start_relay()
        return True

    def disconnect(self, key, **kw):
        self.stop_relay()
        for code in self.toggles:
            self.show_toggle(code, None)
        for job in (self.poll_job, self.tune_job):
            if job:
                self.after_cancel(job)
        self.poll_job = self.tune_job = None
        self.tune_target = None
        self.no_answer = 0
        self.last_vfo, self.vfo_stale = None, False
        self.vfo_offset, self.suspect_vfo = {}, set()
        self.last_tune = 0.0  # つないだ直後に、すぐ周波数を読めるように
        if self.radio:
            self.radio.close()
            self.radio = None
        self.set_connected(False)
        self.wpm_known = self.pwr_known = False
        self.update_wpm_label()
        self.update_pwr_label()
        self.say(key, **kw)
        self.show_status(None)

    # スライダー
    def scale_max(self):
        return 1000 if self.x10_var.get() else 100

    def scale_step(self):
        return 100 if self.x10_var.get() else 10

    def set_scale_range(self):
        # resolution を 10（×10 のときは 100）にすると、その数字ごとにカチッと止まる
        m = self.scale_max()
        self.scale.config(from_=-m, to=m, resolution=self.scale_step(), tickinterval=m // 2)

    def set_offset_value(self, v):
        self.offset_hz = snap(v, self.scale_step(), self.scale_max())
        self.off_var.set(self.offset_hz)
        self.update_off_label()

    def slider_moved(self):
        # 人が動かしているときだけ、スライダーの値をずらす量にする
        # （無線機に合わせてスライダーを動かしたときは、本当の値を目盛りで丸めないように）
        if self.slide_moved("OFF", self.off_var):
            self.offset_hz = int(self.off_var.get())
            self.update_off_label()

    def slider_released(self):
        self.offset_hz = int(self.off_var.get())
        self.update_off_label()
        if self.offset_hz:
            self.clar_var.set(True)  # OFF のときにスライダーを動かしたら TX CLAR ON にする
        self.apply()

    def clar_toggled(self):
        """TX CLAR のチェック。外したらスライダーも無線機も 0 Hz・OFF にする。付けたら外す前の量で ON（v2.4.0）。"""
        if not self.clar_var.get():
            self.remember_and_zero()
        elif self.offset_hz == 0 and self.vfo_prev.get(self.cur_vfo()):
            self.follow_radio_offset(self.vfo_prev[self.cur_vfo()])  # ±100 Hz を超えていれば ×10 の目盛りにもする
        self.apply()

    def remember_and_zero(self):
        """今の量を覚えてから、スライダーを 0 にする（チェックを付け直したときに戻すため）。"""
        if self.offset_hz and self.vfo_prev.get(self.cur_vfo()) != self.offset_hz:
            self.vfo_prev[self.cur_vfo()] = self.offset_hz
            self.save_settings()
        self.set_offset_value(0)

    def show_clar_state(self, on, hz):
        """チェックとスライダーを、この状態にする（無線機には送らない）。"""
        self.clar_var.set(bool(on))
        if on:
            self.follow_radio_offset(hz)
        else:
            self.set_offset_value(0)

    def cur_vfo(self):
        return self.radio.vfo if self.radio else (self.last_vfo or "A")

    def remember_vfo(self, vfo, on, hz):
        """この VFO の TX CLAR の状態を覚える。変わったら設定ファイルにも書く。"""
        self.vfo_offset[vfo] = (bool(on), int(hz))
        if self.saved_clar.get(vfo) != (bool(on), int(hz)):
            self.saved_clar[vfo] = (bool(on), int(hz))
            self.save_settings()

    def load_vfo_clar(self):
        clar, prev = {}, {}
        for v in "AB":
            try:
                on, hz = self.settings.get("vfo_clar", {})[v]
                if abs(int(hz)) <= MAX_OFFSET:
                    clar[v] = (bool(on), int(hz))
            except Exception:
                pass
            try:
                hz = int(self.settings.get("vfo_prev", {})[v])
                if 0 < abs(hz) <= MAX_OFFSET:
                    prev[v] = hz
            except Exception:
                pass
        return clar, prev

    def wheel_rev_toggled(self):
        self.knob.reverse = bool(self.wheel_rev_var.get())
        self.save_settings()

    def offset_after_freq(self):
        """周波数を送るときに続けて送る命令。無線機は CAT で周波数を変えるとずれを 0 にするので、ON なら入れ直す。"""
        return cmd_set_offset(self.offset_hz) if self.clar_var.get() else ""

    def matches(self, st, on, hz):
        """無線機の状態が、このソフトの思う状態（TX CLAR の ON/OFF とずれ）と同じか。OFF なら、ずらしていなければよい。"""
        shifting = bool(st and st["tx_clar"] and not st["rx_clar"])
        if not on:
            return bool(st) and not shifting
        return shifting and st["offset"] == hz

    def toggle_x10(self):
        """×10 を切り替えたら、ずれの量も 10 倍（または 1/10）にする。"""
        v = self.offset_hz
        v = v * 10 if self.x10_var.get() else v / 10
        self.set_scale_range()
        self.set_offset_value(v)
        if self.clar_var.get():
            self.apply()

    def follow_radio_offset(self, hz):
        """無線機の CLAR で変えたずれに、スライダーと表示を合わせる（無線機には送らない）。"""
        self.offset_hz = int(hz)
        want_x10 = abs(hz) > 100  # ±100 Hz を超えたら ×10 の目盛りにする
        if want_x10 != bool(self.x10_var.get()):
            self.x10_var.set(want_x10)
            self.set_scale_range()
        m, step = self.scale_max(), self.scale_step()
        self.off_var.set(max(-m, min(m, int(round(hz / step)) * step)))
        self.update_off_label()
        self.save_settings()

    def update_off_label(self):
        self.off_lbl.config(text=f"{self.offset_hz:+d} Hz")

    def get_offset(self):
        hz = int(self.offset_hz)
        if abs(hz) > MAX_OFFSET:
            raise ValueError(self.t("e_offset_range", max=MAX_OFFSET))
        return hz

    def apply(self, restored=False):
        if not self.radio:
            return
        try:
            hz = self.get_offset()
        except ValueError as e:
            messagebox.showwarning(self.t("app_name"), str(e))
            return
        try:
            if self.radio.vfo_changed():
                # 前に読んだときから A/B が切り替わっていた。この値は前の VFO のものなので送らず、読み直す（v2.3.0）
                catlog("# apply: A/B が変わっていたので送らない")
                self.vfo_stale = True
                self.refresh_soon()
                return
            before = self.radio.vfo
            on = bool(self.clar_var.get())
            st = self.radio.apply_tx_offset(hz) if on else self.radio.set_clar_off()
            self.last_cf_write = time.monotonic()
        except Exception as e:
            self.disconnect("m_lost", e=e)
            return
        if self.radio.vfo != before:
            # 送っている間に A/B が切り替わった → 両方の VFO をあとで覚えた値に戻す
            catlog(f"# apply: 送っている間に {before} → {self.radio.vfo}")
            self.suspect_vfo.update((before, self.radio.vfo))
            self.vfo_stale = True
            self.refresh_soon()
            return
        ok = self.matches(st, on, hz)
        if not restored and ok:
            self.remember_vfo(before, on, hz)  # 人が決めた状態を、この VFO の状態として覚える
            self.suspect_vfo.discard(before)
        self.save_settings()
        self.show_status(st)
        if not ok:
            self.say("m_mismatch")
        elif not on:
            self.say("m_clar_set_off")
        elif restored:
            self.say("m_restored", hz=hz)
        else:
            self.say("m_shifted", hz=hz)

    def sync_tx_shift(self, st):
        """無線機の送信のずれと、このソフトのずらす量をそろえる。
        - このソフト（つまみ・四捨五入）や中継したログソフトで周波数を変えた直後に、ずれが外れていたら
          → 無線機が外したと考えて、元のずれに戻す。
        - それ以外でずれが違っていたら → 無線機の CLAR で人が変えたと考えて、このソフトが合わせる。"""
        if not st or not self.radio or self.tuning_now() or "OFF" in self.dragging:
            return
        hz = self.offset_hz
        if self.matches(st, self.clar_var.get(), hz):
            return
        now = time.monotonic()
        if self.clar_var.get() and now - self.last_freq_change < FREQ_CHANGE_WINDOW_S:
            if now - self.last_restore >= RESTORE_GAP_S:  # 直らないときに送り続けない
                self.last_restore = now
                self.apply(restored=True)
            return
        if st["tx_clar"] and not st["rx_clar"]:
            self.clar_var.set(True)
            self.follow_radio_offset(st["offset"])
            self.say("m_follow", hz=st["offset"])
        else:
            # 無線機で TX CLAR が OFF にされた（または RX CLAR が ON）→ チェックを外し、スライダーを 0 にする（無線機には送らない）
            self.clar_var.set(False)
            self.remember_and_zero()
            self.say("m_clar_off")

    # つまみ
    def tuning_now(self):
        return self.tune_job is not None or time.monotonic() - self.last_tune < TUNE_HOLD_S

    def on_knob(self, steps):
        if not self.radio or not self.last_st or self.vfo_stale:  # A/B が変わった直後は、新しい VFO を読むまで待つ
            return
        base = self.tune_target if self.tune_target is not None else self.last_st["freq"]
        if self.tune_target is None and base != self.step_freq:
            # 回し始めたとき、外（本体のダイヤル・ログソフト）で周波数が変わっていたら、今の周波数に合う目盛りにする
            self.tune_step_var.set(step_for_freq(base))
        self.tune_target = max(FREQ_MIN, min(FREQ_MAX, base + steps * self.tune_step_var.get()))
        self.last_tune = time.monotonic()
        self.show_status(dict(self.last_st, freq=self.tune_target), keep=True)
        if self.tune_job is None:  # 送りすぎないよう、少しまとめてから送る
            self.tune_job = self.after(TUNE_SEND_MS, self.flush_tune)

    def flush_tune(self):
        """つまみの周波数を無線機に送る。送れたら True。"""
        self.tune_job = None
        if not self.radio or self.tune_target is None:
            return False
        try:
            if self.radio.vfo_changed():
                # 回している間に A/B ボタンが押された。前の VFO の周波数を新しい VFO に送らず、ずれも上書きしない。
                # 回している間は読み直さないので、すぐ読み直して新しい VFO の周波数・ずれを表示する（v2.3.0）
                self.tune_target = None
                self.last_tune = 0.0
                self.vfo_stale = True
                self.refresh_soon()
                return False
            # 無線機は CAT で周波数を変えると、ずれの値を 0 にする（TX CLAR の ON は残る。2026-12-04 実機）。
            # そこで周波数（B で運用中なら FB）とずれの値を 1 回にまとめて送り、間をできるだけ短くする。
            # ON は送り直さない（命令が 1 つ減り、A/B を押した瞬間と重なりにくい。外れていたら sync_tx_shift が戻す）（v2.3.1）
            self.radio.send(cmd_set_freq(self.tune_target, self.radio.vfo) + self.offset_after_freq())
            self.last_cf_write = time.monotonic()
            if self.check_cf_vfo():
                return False
        except Exception as e:
            self.disconnect("m_lost", e=e)
            return False
        self.step_freq = self.tune_target
        self.last_tune = self.last_freq_change = time.monotonic()
        return True

    def check_cf_vfo(self):
        """ずれ（CF）を送った後に、送っている最中に A/B が押されなかったか VS で確かめる。
        押されていたら、CF は新しい VFO に効いてしまい（前の VFO の値がコピーされる）、前の VFO は周波数を変えたときに
        外れたずれが戻らないまま（0 になる）かもしれない（2026-12-03 実機）。両方を「あやしい」に入れ、
        その VFO を読んだとき覚えておいた値に戻す（poll。新しい方はすぐ読み直す）。押されていたら True。"""
        old = self.radio.vfo
        if not self.radio.vfo_changed():
            return False
        catlog(f"# 送っている間に {old} → {self.radio.vfo}")
        self.suspect_vfo.update((old, self.radio.vfo))
        self.tune_target = None
        self.last_tune = 0.0
        self.vfo_stale = True
        self.refresh_soon()
        return True

    def knob_released(self):
        """つまみから手を離したら、待たずに最後の周波数と送信のずれを送る。"""
        if self.tune_job is not None:
            self.after_cancel(self.tune_job)
            self.flush_tune()

    def poll(self):
        self.poll_job = None
        if not self.radio:
            return
        # 回している間は、表示が古い値に戻らないよう読まない。電源を切っている最中も読まない
        if not self.tuning_now() and not self.powering_off:
            try:
                st = self.radio.status()
            except Exception as e:
                self.disconnect("m_lost", e=e)
                return
            self.tune_target = None
            self.show_status(st)
            if not st:
                # 返事が無い。COM ポートは無線機の電源が切れていても開いたままなので、エラーにはならない。
                # 続けて返事が無ければ、本体で電源を切ったと考えて切断する（v2.2.0。ボタンが「電源を切る」「切断」の
                # ままだったユーザー報告）。ほかの読み出しは、待ち時間で画面が止まるのでしない。
                self.no_answer += 1
                if self.no_answer >= NO_ANSWER_LIMIT:
                    self.radio_on = False
                    self.disconnect("m_no_answer")
                    return
                self.poll_job = self.after(POLL_MS, self.poll)
                return
            self.no_answer = 0
            vfo = st.get("vfo")
            calm = time.monotonic() - self.last_cf_write >= SUSPECT_S   # 周波数・ずれを送ってから 2 秒たった
            switched = vfo != self.last_vfo
            if switched:
                if self.last_vfo is not None:
                    # A/B ボタンで切り替わった。ずれは VFO ごとに無線機が覚えているので、このソフトの値で戻さず、
                    # 無線機の値に合わせる（直前につまみを回していても「無線機が外した」とは考えない）
                    self.last_freq_change = 0.0
                    if not calm:
                        # 送ってすぐの切り替わり: 送った CF が新しい VFO に効いた（コピー）、前の VFO で無線機が
                        # 外したずれが戻っていない（0）、無線機が遅れて外す、のどれかがありうる → 両方をあやしいとする
                        self.suspect_vfo.update((self.last_vfo, vfo))
                    catlog(f"# 切り替わり {self.last_vfo} → {vfo} calm={calm} 覚えた値={self.vfo_offset}")
                self.last_vfo = vfo
            self.vfo_stale = False
            want = self.vfo_offset.get(vfo)
            if switched and want is not None:
                # VFO が変わった（つないだ直後も）: 画面をこの VFO の覚えた状態にする。前の VFO の量を
                # この VFO の「OFF にする前の量」と取り違えないように、無線機と比べる前にそろえる
                self.show_clar_state(*want)
            if vfo in self.suspect_vfo:
                # 切り替わりのころに送った CF が、この VFO に効いたかもしれない → 覚えておいた値と違えば戻す。
                # 落ち着く（送ってから 2 秒）までは見張り続ける（無線機が遅れて外すことがあるため）
                if calm or want is None:
                    self.suspect_vfo.discard(vfo)
                if want is not None and not self.matches(st, *want):
                    catlog(f"# {vfo} を {st['offset']} から覚えた値 {want} に戻す")
                    self.show_clar_state(*want)
                    self.apply(restored=True)
                    st = None
            if st:
                self.sync_tx_shift(st)
            if not self.radio:
                return
            # この VFO のずれを覚える（落ち着いていて、あやしくなく、無線機とこのソフトの値がそろっているときだけ）
            st = self.last_st
            if (calm and vfo not in self.suspect_vfo and st and st.get("vfo") == vfo
                    and self.matches(st, self.clar_var.get(), self.offset_hz)):
                self.remember_vfo(vfo, bool(self.clar_var.get()), self.offset_hz)
            self.poll_count += 1
            if self.poll_count % CW_EVERY == 0:  # CW・パワー・フィルターは約 1 秒ごと（周波数の読み直しを速くするため）
                try:
                    self.refresh_cw()
                except Exception as e:
                    self.disconnect("m_lost", e=e)
                    return
        if self.poll_job is None:  # 中継の refresh_soon で別に予約されていなければ
            self.poll_job = self.after(POLL_MS, self.poll)

    def show_status(self, st, keep=False):
        if not keep:
            self.last_st = st
        self.mark_buttons(st)
        if not st:
            self.rx_lbl.config(text="---")
            self.mode_lbl.config(text="")
            self.tx_lbl.config(text="---", foreground="")
            self.txd_lbl.config(text="")
            self.clar_lbl.config(text="CLAR ---")
            return
        rx = st["freq"] + (st["offset"] if st["rx_clar"] else 0)
        tx = st["freq"] + (st["offset"] if st["tx_clar"] else 0)
        self.rx_lbl.config(text=f"{fmt_freq(rx)} Hz")
        self.mode_lbl.config(text=st["mode"])
        shifted = tx != rx
        self.tx_lbl.config(text=f"{fmt_freq(tx)} Hz", foreground="#c62828" if shifted else "")
        self.txd_lbl.config(text=self.t("txd_shift", d=tx - rx) if shifted else self.t("txd_same"))
        self.clar_lbl.config(text=self.t("clar_line", o=st["offset"], rx="ON" if st["rx_clar"] else "OFF",
                                         tx="ON" if st["tx_clar"] else "OFF"))

    def on_close(self):
        """×で閉じるとき。無線機の電源が入っていたら「電源も切りますか？」と聞く。
        はい → 切れたのを確かめてから閉じる／いいえ → そのまま閉じる／キャンセル → 閉じない。"""
        if self.powering_off:  # 電源を切っている最中（1～2 秒）は待ってもらう
            return
        if not self.radio_on or self.power_busy:
            self.finish_close()
            return
        r, temp = self.radio, False
        if not r:
            # 切断中: 本当に電源が入っているか確かめる。開けない（ほかのソフトが使っている）・返事が無いなら、聞かずに閉じる
            port = self.port_var.get().split(" ")[0]
            try:
                r = Radio.open(port, int(self.baud_var.get()))
                temp = True
                alive = r.identify().startswith("ID")
            except Exception:
                alive = False
            if not alive:
                if temp:
                    r.close()
                self.finish_close()
                return
        ans = messagebox.askyesnocancel(self.t("app_name"), self.t("q_close_power_off"))
        if not ans:
            if temp:
                r.close()
            if ans is False:  # いいえ: 電源は入れたまま閉じる
                self.finish_close()
            return            # キャンセル: 閉じない
        self.closing = True
        self.power_off(r, temp, confirm=False)

    def finish_close(self):
        self.save_settings()
        for job in (self.poll_job, self.tune_job):  # 閉じた後に動かないように、予約を取り消す
            if job:
                self.after_cancel(job)
        self.poll_job = self.tune_job = None
        self.stop_relay()
        if self.radio:
            self.radio.close()
        self.destroy()


# ---------------------------------------------------------------- 自己テスト

class FakeFTDX10:
    """本物の代わりに CAT コマンドに答える、テスト用のにせ無線機。"""

    def __init__(self):
        self.freq, self.offset, self.rx, self.tx = 7041000, 0, False, False
        self.vals = {"KR": "1", "BI": "0", "KS": "025", "PC": "050"}
        self.width, self.roof = 13, "2"
        self.mode = "2"
        self.vfo, self.freq_b, self.mode_b, self.has_vs = "0", 10120000, "3", True
        self.fa_clears_clar = False
        self.vs_glitch = 0
        self.power, self.woke = True, False
        self.ignore_ps0 = 0
        self.out = b""
        self.log = []

    def reset_input_buffer(self):
        self.out = b""

    def flush(self):
        pass

    def close(self):
        pass

    def write(self, data):
        for c in data.decode().split(";"):
            if not c:
                continue
            self.log.append(c + ";")
            if not self.power:  # 電源が切れている間は答えない。何か来たら起き、起きた後の PS1 で電源が入る
                if c == "PS1" and self.woke:
                    self.power = True
                self.woke = True
                continue
            if c == "PS0":
                if self.ignore_ps0 > 0:  # 電源を切る命令を聞きのがすまね
                    self.ignore_ps0 -= 1
                else:
                    self.power, self.woke = False, False
            elif c == "PS":
                self.out += b"PS1;"
            elif c == "ID":
                self.out += b"ID0761;"
            elif c in ("IF", "OI"):
                f, m = (self.freq, self.mode) if c == "IF" else (self.freq_b, self.mode_b)
                self.out += (f"{c}001{f:09d}{'-' if self.offset < 0 else '+'}"
                             f"{abs(self.offset):04d}{int(self.rx)}{int(self.tx)}{m}00000;").encode()
            elif c == "VS" and self.has_vs:
                if self.vs_glitch > 0:  # A/B を押した直後に「?;」を返す実機のまね
                    self.vs_glitch -= 1
                    self.out += b"?;"
                else:
                    self.out += f"VS{self.vfo};".encode()
            elif c.startswith("FB") and len(c) > 2:
                self.freq_b = int(c[2:])
                if self.fa_clears_clar:
                    self.offset = 0
            elif c.startswith("CF001"):
                self.offset = int(c[5:10])
            elif c.startswith("CF000"):
                self.rx, self.tx = c[5] == "1", c[6] == "1"
            elif c == "RC":
                self.offset = 0
            elif c.startswith("FA") and len(c) > 2:
                self.freq = int(c[2:])
                if self.fa_clears_clar:  # CAT で周波数を変えると、ずれの値が 0 になる（TX CLAR の ON は残る）実機のまね
                    self.offset = 0
            elif c == "FA":
                self.out += f"FA{self.freq:09d};".encode()
            elif c[:2] in self.vals:
                code, body = c[:2], c[2:]
                if body:
                    self.vals[code] = body.zfill(len(self.vals[code]))
                else:
                    self.out += f"{code}{self.vals[code]};".encode()
            elif c.startswith("MD0") and len(c) == 3:
                self.out += b"MD03;"
            elif c.startswith("MD0"):
                if self.vfo == "1":
                    self.mode_b = c[3]
                else:
                    self.mode = c[3]
            elif c.startswith("BS"):  # バンドを変えると、そのバンドで最後に使った周波数・モードになる（ここでは下端 + 74 kHz・DATA-U）
                f = next(lo for _, code, lo, _ in BANDS if code == c[2:]) + 74000
                if self.vfo == "1":
                    self.freq_b, self.mode_b = f, "C"
                else:
                    self.freq, self.mode = f, "C"
                self.offset = 0
            elif c == "SH0":
                self.out += f"SH00{self.width:02d};".encode()
            elif c.startswith("SH00") and len(c) == 6:
                self.width = int(c[4:])
            elif c == "RF0":
                self.out += f"RF0{'6729A'['12345'.index(self.roof)] if self.roof in '1245' else '6'};".encode()
            elif c.startswith("RF0") and len(c) == 4:
                self.roof = c[3]

    def read_until(self, term):
        i = self.out.find(term)
        if i < 0:
            d, self.out = self.out, b""
            return d
        d, self.out = self.out[:i + 1], self.out[i + 1:]
        return d


def fake_rigctld(fake):
    """テスト用の、にせの rigctld（本物の Hamlib 4.7.1 の返し方のまね）。→ (待ち受けるソケット, アドレス)"""
    srv = socket.create_server(("127.0.0.1", 0))
    fake.stopped = False   # rigctld を閉じてある

    def serve(con):
        with con, con.makefile("rb") as lines:
            for line in lines:
                if fake.stopped:
                    return
                verb, rest = line.decode().rstrip("\n").split(" ", 1)
                if verb == "+\\set_powerstat":
                    fake.log.append(verb)
                    fake.power = True
                    con.sendall(b"set_powerstat: 1\nRPRT 0\n")
                    continue
                cmd = rest if verb == "+w" else rest.rsplit(" ", 1)[0]
                fake.out = b""
                fake.write(cmd.encode())
                if verb == "+w" and not fake.out:
                    time.sleep(RIGCTLD_TIMEOUT_S * 1.5)  # 返事が無いと、本物も長く待つ
                    con.sendall(f"send_cmd: {cmd}\nReply: RPRT -5\n".encode())
                    continue
                con.sendall(f"send_cmd: {cmd}\n".encode())  # 分かれて届いても読めるか
                time.sleep(0.005)
                con.sendall(b"Reply: " + (fake.out if verb == "+w" else b"") + b"\0RPRT 0\n")

    def accept():
        while True:
            try:
                con = srv.accept()[0]
            except OSError:
                return
            threading.Thread(target=lambda: quiet(con), daemon=True).start()

    def quiet(con):
        try:
            serve(con)
        except OSError:  # 相手が先に切った
            pass
    threading.Thread(target=accept, daemon=True).start()
    return srv, srv.getsockname()


def selftest_rigctld():
    """rigctld 経由（v2.10.0）: 読み出し・設定・返事が無いとき・つなぎ直し。"""
    from unittest import mock
    fake = FakeFTDX10()
    srv, addr = fake_rigctld(fake)
    with srv, mock.patch.dict(globals(), RIGCTLD_ADDR=addr):
        r, baud, info = find_radio(RIGCTLD, 38400)
        assert r and baud == 38400 and info == "ID0761;", info
        st = r.apply_tx_offset(-70)
        assert st["offset"] == -70 and st["tx_clar"] and "RC;" not in fake.log, fake.log
        r.send(cmd_set_freq(14062000) + cmd_set_offset(50))  # 2 つまとめた設定
        st = r.status()
        assert st["freq"] == 14062000 and st["offset"] == 50 and st["vfo"] == "A", st
        r.send("KS031;")
        assert r.read_int("KS") == 31 and r.relay("FA;") == "FA014062000;"
        # 電源が切れて返事が無い: 決めた時間でやめ、次はつなぎ直して、遅れた返事を取り違えない
        fake.power = False
        t = time.monotonic()
        assert r.identify() == "" and time.monotonic() - t < RIGCTLD_TIMEOUT_S + 0.4
        r.send(CMD_POWER_ON)  # 電源を入れる命令は rigctld に 1 回だけ頼む（画面は 2 回送る）
        r.send(CMD_POWER_ON)
        r.close()
        for i in range(20):
            if probe_radio(RIGCTLD, 38400):
                break
        assert fake.power and "PS1;" not in fake.log and fake.log.count("+\\set_powerstat") == 1, fake.log
        r = find_radio(RIGCTLD, 38400)[0]
        assert r.identify() == "ID0761;" and r.read_int("KS") == 31
        r.close()
    with mock.patch.dict(globals(), RIGCTLD_ADDR=addr):  # rigctld が動いていない
        assert find_radio(RIGCTLD, 38400)[0] is None and not probe_radio(RIGCTLD, 38400)


def selftest_rigctld_power():
    """rigctld 経由の画面で電源を入れる（v2.11.0）: rigctld を閉じて直接送る・分からなければ rigctld に頼む。番号の選び方も"""
    import tempfile
    from unittest import mock
    lines = ('11\tC:\\あ b\\rigctld-wsjtx.exe\t"C:\\あ b\\rigctld-wsjtx.exe"  -m 1042 -r COM7 -s 38400 -T 127.0.0.1\r\n'
             '12\tC:\\r.exe\trigctld.exe --model=3081 -r \\\\.\\COM19 -s 115200 -t 4533\r\n13\t\t\r\n14\tr\tr -m 2 -r 127.0.0.1:5 -t4599\n')
    got = parse_rigctlds(lines)
    assert [(r["pid"], r["tcp"], r["com"], r["baud"], r["model"]) for r in got] == [
        (11, 4532, "COM7", 38400, 1042), (12, 4533, "COM19", 115200, 3081), (14, 4599, None, None, 2)], got
    fake, direct = FakeFTDX10(), []
    srv, addr = fake_rigctld(fake)
    real = Radio.open.__func__
    known = [dict(pid=1, exe="", cmd="", tcp=addr[1], com="COM7", baud=38400, model=1042),
             dict(pid=2, exe="", cmd="", tcp=4533, com="COM9", baud=115200, model=3081)]

    def fake_open(cls, port, baud, timeout=0.3):
        if port == RIGCTLD:
            return real(cls, port, baud, timeout)
        assert (port, baud) == ("COM7", 38400)
        if not fake.stopped:
            raise PermissionError("busy")
        direct.append(port)
        return Radio(fake)

    def stop(info):
        assert info["pid"] == 1 and not fake.power
        fake.stopped = True

    def resume():
        fake.stopped = False
    answer = [None]
    with srv, tempfile.TemporaryDirectory() as d, mock.patch.dict(
            globals(), RIGCTLD_ADDR=addr, find_rigctlds=lambda: known, stop_rigctld=stop, resume_rigctld=resume,
            SETTINGS_PATH=os.path.join(d, "s.json"), OLD_SETTINGS_PATH=os.path.join(d, "o.json"),
            messagebox=mock.Mock(), list_serial_ports=lambda: [], POWER_WAKE_MS=100, POWER_RETRY_MS=100, RIGCTLD_OFF_CHECK_S=1.0),\
            mock.patch.object(simpledialog, "askinteger", lambda *a, **k: answer[0]), mock.patch.object(Radio, "open", classmethod(fake_open)):
        with open(SETTINGS_PATH, "w", encoding="utf-8") as f:
            json.dump({"port": RIGCTLD}, f)
        a = App()
        a.withdraw()
        errors = []
        a.report_callback_exception = lambda *e: errors.append(e[1])

        def spin(cond, what):
            end = time.monotonic() + 12
            while not cond():
                assert time.monotonic() < end, (what, a.last_msg, fake.log[-5:])
                a.update()
                time.sleep(0.01)
        # 番号: 動いているものだけ（ほかの機種は出さない）・手で入れる・取り消す・一覧から選ぶ
        spin(lambda: a.rigctlds, "find")
        assert list(a.port_box["values"]) == [f"{RIGCTLD} {addr[1]}  " + a.t("rigctld_running"), a.t("rigctld_enter")]
        for answer[0], want in ((4600, 4600), (None, 4600)):
            a.port_var.set(a.t("rigctld_enter"))
            a.port_chosen()
            assert RIGCTLD_ADDR[1] == want and a.port_var.get() == f"{RIGCTLD} {want}" and a.load_settings()["rigctld_tcp"] == want
        a.port_var.set(a.port_box["values"][0])
        a.port_chosen()
        assert RIGCTLD_ADDR == addr and a.connect()
        for case in ("restart", "ask"):
            a.power_pressed()
            spin(lambda: not a.powering_off, case)
            assert not fake.power and not a.radio
            fake.woke = False
            direct.clear()
            if case == "ask":   # rigctld の起動の命令が分からない
                known.clear()
            a.power_pressed()
            spin(lambda: not a.power_busy, case)
            assert fake.power and a.radio and a.last_msg[0] == "m_connected_rigctld" and not fake.stopped, (case, a.last_msg)
            assert bool(direct) == (case == "restart"), case
        # もう入っていた: rigctld は閉じずにつなぐ
        a.disconnect("m_disconnected")
        a.set_radio_on(False)
        direct.clear()
        a.power_pressed()
        spin(lambda: not a.power_busy, "already")
        assert a.radio and a.last_msg[0] == "m_already_on" and not direct
        a.finish_close()
        assert not errors, errors


def selftest():
    assert cmd_set_offset(500) == "CF001+0500;"
    assert cmd_set_offset(-1200) == "CF001-1200;"
    assert cmd_set_offset(0) == "CF001+0000;"
    assert cmd_clar_switch(False, True) == "CF00001000;"
    assert cmd_clar_switch(False, False) == "CF00000000;"
    for bad in (10000, -9991):
        try:
            cmd_set_offset(bad)
            raise AssertionError("範囲外が通った")
        except ValueError:
            pass
    sample = "IF001014250000-030001200000;"
    assert len(sample) == 28
    st = parse_if(sample)
    assert st == {"freq": 14250000, "offset": -300, "rx_clar": False, "tx_clar": True, "mode": "USB"}, st
    assert parse_if("?;") is None

    fake = FakeFTDX10()
    r = Radio(fake)
    assert r.identify() == "ID0761;"
    st = r.apply_tx_offset(-750)
    assert st["offset"] == -750 and st["tx_clar"] and not st["rx_clar"], st
    assert "RU" not in "".join(fake.log)  # CF で済んだので予備は使っていない
    st = r.clear()
    assert st["offset"] == 0 and not st["tx_clar"], st
    assert cmd_set_freq(7041000) == "FA007041000;" and cmd_set_freq(50313000) == "FA050313000;"
    r.send(cmd_set_freq(14074000))
    assert r.status()["freq"] == 14074000
    # VFO-B（A/B ボタンで B）: OI を読み、周波数は FB で変える。A は動かさない（v2.3.0）
    assert cmd_set_freq(10120000, "B") == "FB010120000;"
    fake.vfo = "1"
    st = r.status()
    assert st["vfo"] == "B" and st["freq"] == 10120000 and st["mode"] == "CW-U", st
    r.send(cmd_set_freq(10125000, r.vfo))
    assert fake.freq_b == 10125000 and fake.freq == 14074000
    assert r.status()["freq"] == 10125000
    fake.vfo = "0"
    assert r.vfo_changed() and r.vfo == "A" and not r.vfo_changed()  # 回している間の A/B の切り替えに気づく
    st = r.status()
    assert st["vfo"] == "A" and st["freq"] == 14074000 and r.vfo == "A", st
    # VS の答えが一瞬乱れても（?;）、聞くのをやめない。1 回なら聞き直しで直り、2 回続けば前の VFO のまま読む（v2.3.1）
    fake.vfo = "1"
    fake.vs_glitch = 1
    st = r.status()
    assert st["vfo"] == "B" and st["freq"] == 10125000 and r.vs_ok, st
    fake.vs_glitch = 2
    st = r.status()
    assert st["vfo"] == "B" and st["freq"] == 10125000 and r.vs_ok, st
    fake.vs_glitch = 2
    fake.vfo = "0"
    assert not r.vfo_changed() and r.vs_ok   # 乱れている間は「変わった」と言わない
    st = r.status()
    assert st["vfo"] == "A" and st["freq"] == 14074000 and r.vs_ok, st
    # VS に答えない無線機: いつも A を読み、VS は何回か聞いてやめる
    fake.has_vs, fake.vfo = False, "1"
    r2 = Radio(fake)
    for i in range(VS_GIVE_UP):
        assert r2.vs_ok and r2.status()["freq"] == 14074000
    assert not r2.vs_ok
    n = fake.log.count("VS;")
    assert r2.status()["vfo"] == "A" and fake.log.count("VS;") == n
    fake.has_vs, fake.vfo = True, "0"
    # CAT で周波数を変えるとずれの値が 0 になる無線機: 周波数とずれを 1 回で送れば戻る。ON は残る（v2.3.1）
    fake.fa_clears_clar = True
    r.apply_tx_offset(600)
    r.send(cmd_set_freq(14075000))
    assert r.status()["offset"] == 0 and r.status()["tx_clar"]
    r.send(cmd_set_freq(14076000) + cmd_set_offset(600))
    st = r.status()
    assert st["freq"] == 14076000 and st["offset"] == 600 and st["tx_clar"] and not st["rx_clar"], st
    fake.fa_clears_clar = False
    r.clear()
    r.send(cmd_set_freq(14074000))  # このあとのテストのために元の周波数に戻す
    assert fmt_freq(7041000) == "7.041.000"

    # 周波数の入力（v2.6.0）
    for t in ("7012.5", "7.0125", "7,012.5 kHz", "7012500", "7.012.500", " 7.012.500 Hz\n", "７０１２．５", "7.0125MHz"):
        assert parse_freq(t) == 7012500, t
    assert [parse_freq(t) for t in ("14062", "50.313", "7", "10118.55", "1.8")] == [14062000, 50313000, 7000000, 10118550, 1800000]
    for t in ("", "abc", "CW", "-7", "7012,5", "144.1 MHz", "145000", "1e3", "7012.5 K1ABC", "10 kHz", "."):
        assert parse_freq(t) is None, t
    # バンド（v2.5.0）
    assert [band_of(f) for f in (7008000, 10120000, 50313000, 9000000, 1800000)] == ["7", "10", "50", None, "1.8"]

    # CW・パワー
    assert r.read_int("KS") == 25 and r.read_value("KR") == "1" and r.read_int("PC") == 50
    r.send("KS032;")
    r.send("BI1;")
    assert r.read_int("KS") == 32 and r.read_value("BI") == "1"

    # 四捨五入
    assert round_to_step(7006880, 100) == 7006900 and round_to_step(7006880, 1000) == 7007000
    assert round_to_step(7006880, 10) == 7006880 and round_to_step(7006885, 10) == 7006890
    assert round_to_step(7006449, 1000) == 7006000 and round_to_step(7006500, 1000) == 7007000

    # フィルター
    assert len(WIDTH_SSB) == 23 and len(WIDTH_CW) == 18
    assert width_table_for("USB") is WIDTH_SSB and width_table_for("CW-U") is WIDTH_CW
    assert width_table_for("FM") is None
    assert cmd_set_width(13) == "SH0013;" and cmd_set_width(5) == "SH0005;"
    # ルーフィングに合わせたスライダーの右端
    assert WIDTH_CW[width_top_index(WIDTH_CW, 300) - 1] == 300 and width_top_index(WIDTH_CW, 300) == 6
    assert WIDTH_CW[width_top_index(WIDTH_CW, 500) - 1] == 500
    assert width_top_index(WIDTH_CW, 3000) == 18 and width_top_index(WIDTH_CW, 12000) == 18
    assert WIDTH_SSB[width_top_index(WIDTH_SSB, 3000) - 1] == 3000 and width_top_index(WIDTH_SSB, 12000) == 23
    assert width_top_index(WIDTH_SSB, 300) == 1
    assert r.read_value("SH0") == "013"
    r.send(cmd_set_width(7))
    assert int(r.read_value("SH0")) == 7
    assert ROOFING_ANSWER[r.read_value("RF0")] == "2"
    r.send("RF04;")
    assert ROOFING_ANSWER[r.read_value("RF0")] == "4"

    # 中継: 読み出しかどうかの見分け
    for c in ("FA;", "IF;", "MD0;", "KS;", "EX010101;", "CF001;", "ID;"):
        assert is_read_cmd(c), c
    for c in ("FA014074000;", "MD03;", "KS025;", "BI1;", "RC;", "SV;", "EX0101011;", "PC050;"):
        assert not is_read_cmd(c), c
    assert split_cmds("FA;IF;\r\nMD0") == (["FA;", "IF;"], "MD0")
    assert r.relay("FA;") == "FA014074000;"
    assert r.relay("FA007074000;") == "" and r.status()["freq"] == 7074000
    assert r.relay("MD0;") == "MD03;"
    assert r.relay("AI;") == "AI0;" and r.relay("AI1;") == "" and "AI1;" not in fake.log
    assert snap(37, 10, 100) == 40 and snap(-12, 10, 100) == -10 and snap(250, 10, 100) == 100
    assert snap(500, 100, 1000) == 500 and snap(5.0, 10, 100) in (0, 10) and snap("x", 10, 100) == 0
    assert [step_for_freq(f) for f in (7008715, 7008710, 7008700, 7008000, 14000000)] == [1, 10, 100, 1000, 1000]
    assert round_to_step(7008715, 1) == 7008715
    # 電源: 切ると答えなくなり、ダミーの後の PS1; で入る
    r.send(CMD_POWER_OFF)
    assert r.identify() == "" and not fake.power
    fake.woke = False     # 上の ID; で起きた分を戻す（本物は起きていられる時間が短い）
    r.send(CMD_POWER_ON)  # ダミー（起こすだけ）
    assert not fake.power
    r.send(CMD_POWER_ON)
    assert fake.power and r.identify() == "ID0761;"
    # 日本語と英語で、{ } の名前がそろっているか
    import string
    for key, pair in TEXTS.items():
        assert len(pair) == 2 and all(pair), key
        names = [sorted({f[1] for f in string.Formatter().parse(s) if f[1]}) for s in pair]
        assert names[0] == names[1], key
    # つないだ瞬間だけ VS が乱れても、次に読めたら B が分かる（v2.4.1）
    fake.vfo, fake.vs_glitch = "1", 2
    r3 = Radio(fake)
    assert r3.status()["vfo"] == "A" and r3.status()["vfo"] == "B"
    # 返事がまったく無いときは、VS を 1 回聞くだけでやめる（画面が長く固まらないように。v2.4.1）
    fake.power, n = False, len(fake.log)
    assert r3.status() is None and fake.log[n:] == ["VS;"]
    # 中継の文字化け・こわれた設定（v2.4.1）
    assert is_cat_cmd("FA;") and is_cat_cmd("EX010101;")
    assert not any(is_cat_cmd(c) for c in ("\ufffd\ufffdFA;", "\x00A;", "?;", ";"))
    assert clean_settings([]) == {} and clean_settings({"baud": "x", "tune_step": None, "port": 3, "x10": True}) == {"x10": True}
    assert clean_settings({"rigctld_tcp": 4600}) and not clean_settings({"rigctld_tcp": 0}) and not clean_settings({"rigctld_tcp": "4600"})
    assert clean_settings({"baud": 9600, "tune_step": 100, "port": "COM5"}) == {"baud": 9600, "tune_step": 100, "port": "COM5"}
    selftest_rigctld()
    selftest_rigctld_power()
    selftest_gui()
    print("selftest OK")


class FakePort:
    """中継のテスト用の、にせの仮想 COM。"""

    def __init__(self, data=b""):
        self.data, self.sent, self.closed = data, b"", False

    in_waiting = property(lambda self: len(self.data))

    def read(self, n):
        d, self.data = self.data, b""
        return d

    def write(self, data):
        self.sent += data

    def open(self):
        pass

    def close(self):
        self.closed = True


def selftest_gui():
    """画面を隠して動かし、にせ無線機につないで確かめる（v2.4.1）。設定は一時フォルダに書き、本物の設定にはさわらない。"""
    import tempfile
    from types import SimpleNamespace
    from unittest import mock
    ports = ["COM3  Enhanced COM Port", "COM5  other", "COM20  com0com"]
    boxes = mock.Mock()
    with tempfile.TemporaryDirectory() as d, mock.patch.multiple(
            sys.modules[__name__], SETTINGS_PATH=os.path.join(d, "s.json"), OLD_SETTINGS_PATH=os.path.join(d, "old.json"),
            list_serial_ports=lambda: list(ports), find_rigctlds=lambda: [], messagebox=boxes):

        def start(settings=None):
            with open(SETTINGS_PATH, "w", encoding="utf-8") as f:
                json.dump({} if settings is None else settings, f)
            app = App()
            app.withdraw()

            def fail(exc, val, tb):  # after やボタンの中のエラーを、だまって捨てない
                errors.append(val)
            app.report_callback_exception = fail
            app.update()
            return app

        def saved():
            with open(SETTINGS_PATH, encoding="utf-8") as f:
                return json.load(f)

        def broken(*a):
            raise OSError("gone")

        errors, fake = [], FakeFTDX10()
        with mock.patch.object(Radio, "open", lambda port, baud, timeout=0.3: Radio(fake)):
            # こわれた設定でも起動でき、保存もできる
            for bad in ([], {"baud": "x"}, {"tune_step": None, "vfo_clar": 5}):
                a = start(bad)
                a.finish_close()
                assert saved()["baud"] == 38400 and saved()["tune_step"] == 10
            # 保存したポートが無いとき、代わりに出したポートで上書きしない。あとで見つかれば、それを選ぶ
            a = start({"port": "COM9"})
            assert a.port_var.get() == ports[0]
            ports.append("COM9  back")
            a.refresh_ports()
            assert a.port_var.get() == "COM9  back"
            ports.pop()
            a.finish_close()
            assert saved()["port"] == "COM9"
            # 選んだポートは「更新」を押しても残る
            a = start({"port": "COM3"})
            a.port_var.set(ports[1])
            a.port_box.event_generate("<<ComboboxSelected>>")
            a.refresh_ports()
            assert a.port_var.get() == ports[1]

            # rigctld（v2.10.0）: 一覧の最後に出る。自分からは選ばない。選んで保存したら、次も選ばれる
            assert a.port_box["values"][-2].startswith(RIGCTLD + " ") and not a.port_var.get().startswith(RIGCTLD)
            assert not any(v.startswith(RIGCTLD) for v in a.relay_box["values"])
            a.settings["port"] = RIGCTLD
            a.refresh_ports()
            assert a.port_var.get().split(" ")[0] == RIGCTLD and a.connect() and a.last_msg[0] == "m_connected_rigctld"
            a.disconnect("m_disconnected")
            assert saved()["port"] == RIGCTLD
            a.port_var.set(ports[1])
            a.keep_port("port", a.port_var)

            # つまみ: 中心を横切っても飛ばない（ゆっくりでも速くても）。ふつうに回せば進む
            k, got = a.knob, []
            k.on_step = got.append

            def drag(points):
                k.prev, k.acc = None, 0.0
                got.clear()
                for i, (x, y) in enumerate(points):
                    (k.drag if i else k.press)(SimpleNamespace(x=k.c + x, y=k.c + y))
                return sum(got)
            assert drag([(x, 1) for x in range(60, -61, -5)]) == 0 and drag([(60, 1), (-60, 1)]) == 0
            circle = [(80 * math.cos(math.radians(t)), 80 * math.sin(math.radians(t))) for t in range(0, 96, 5)]
            assert drag(circle) == 9 and drag(circle[::-1]) == -9
            k.on_step = a.on_knob

            # スライダー: 触れただけ・Tab キーで来ただけでは送らない。動かしたら送る
            assert a.connect() and saved()["port"] == "COM5"
            fake.offset, fake.tx, fake.width = 35, True, 0
            a.poll()
            a.poll()
            assert a.offset_hz == 35 and a.width_default
            fake.log.clear()
            for code, var, done in (("OFF", a.off_var, a.slider_released), ("SH", a.width_var, lambda: a.scale_released("SH"))):
                for key in (False, True):
                    a.slide_begin(code, var, key)
                    a.slide_end(code, var, key, done)
                a.slide_end(code, var, True, done)  # Tab で移ってきたとき（押したのは前の部品）
            assert not fake.log and not a.dragging and fake.offset == 35 and a.offset_hz == 35 and a.width_default
            a.slide_begin("OFF", a.off_var, False)
            a.off_var.set(70)
            a.slider_moved()
            assert a.offset_hz == 70
            a.slide_end("OFF", a.off_var, False, a.slider_released)
            assert fake.offset == 70 and fake.tx
            a.slide_begin("SH", a.width_var, True)
            a.width_var.set(5)
            a.slide_end("SH", a.width_var, True, lambda: a.scale_released("SH"))
            assert fake.width == 5 and not a.width_default
            a.set_power(20)
            assert fake.vals["PC"] == "020"

            # 中継: 文字化けは捨てて、接続も中継も続ける
            a.relay_ser = FakePort(b"\xfe\xfe\x94\xe0\x03\xfd;FA;")
            a.relay_loop()
            assert a.radio and a.relay_ser.sent == f"FA{fake.freq:09d};".encode()
            a.stop_relay()

            # CW-U・バンドのボタン（v2.5.0）: つないだだけでは送らない。押すと切り替わり、ずれは残る。つまみの送り残しは送らない
            assert not any(c.startswith(("BS", "MD0")) for c in fake.log)
            green = "#2e7d32"
            for vfo in "01":
                fake.vfo = vfo
                a.last_tune = 0.0
                a.poll()
                a.clar_var.set(True)
                a.set_offset_value(70)
                a.apply()
                fake.log.clear()
                a.on_knob(3)
                a.band_btns["21"].invoke()
                a.poll()
                assert (fake.freq_b if vfo == "1" else fake.freq) == 21074000 and fake.offset == 70 and fake.tx, fake.log
                assert not any(c[:2] in ("FA", "FB") for c in fake.log) and a.tune_job is None
                assert a.last_st["mode"] == "DATA-U" and a.band_btns["21"]["bg"] == green != a.band_btns["7"]["bg"]
                assert all(b["bg"] != green for b in a.mode_btns.values())
                for name in ("CW-L", "CW-U"):
                    a.mode_btns[name].invoke()
                    assert a.last_msg == ("m_mode", {"v": name})
                    a.poll()
                    assert a.last_st["mode"] == name and fake.offset == 70
                    assert [n for n, b in a.mode_btns.items() if b["bg"] == green] == [name]
                # 周波数の貼り付け（v2.6.0）: 使っている VFO だけが変わる。ずれは残る。読めない文字なら送らず、欄を残す
                a.last_tune = 0.0
                a.freq_edit_open()
                fake.log.clear()
                for text in ("abc", "14062.5"):
                    a.freq_entry.delete(0, "end")
                    a.freq_entry.insert(0, text)
                    a.freq_edit_done()
                    assert a.freq_editing == (text == "abc") and bool(fake.log) == (text != "abc"), fake.log
                assert (fake.freq_b if vfo == "1" else fake.freq) == 14062500 and fake.offset == 70
                assert a.last_msg[0] == "m_freq_set" and a.tune_step_var.get() == 100
                assert not any(c.startswith("MD0") for c in fake.log)
                # 右クリック（v2.8.1）: 開いていなければ欄を開いてメニューを出す。貼り付けは中身を入れ替えるだけで、まだ送らない
                n = len(fake.log)
                with mock.patch.object(a, "clipboard_get", lambda: " 7012.5\n"), mock.patch.object(a.freq_menu, "tk_popup") as pop:
                    a.freq_menu_open(SimpleNamespace(x_root=0, y_root=0))
                    assert a.freq_editing and pop.called and a.freq_menu.entrycget(0, "state") == "normal"
                    a.freq_menu.invoke(0)
                assert a.freq_entry.get() == "7012.5" and len(fake.log) == n
                a.freq_edit_close()  # Esc: 何も送らない
                assert not a.freq_editing and fake.log.count("FA014062500;") + fake.log.count("FB014062500;") == 1
                a.last_tune = 0.0
                a.poll()
            fake.vfo = "0"
            a.poll()

            # 四捨五入: 送れたらお知らせ。通信が切れたときは「切れました」を残す
            for ok in (True, False):
                a.last_st = dict(a.last_st, freq=7041234)
                a.tune_target = None
                a.tune_step_var.set(100)
                if not ok:
                    a.radio.send = broken
                a.round_freq()
                assert a.last_msg[0] == ("m_round" if ok else "m_lost") and bool(a.radio) == ok
            assert fake.freq == 7041200

            # 返事が無くなったら、決めた回数で切断する
            assert a.connect()
            fake.power = False
            for i in range(NO_ANSWER_LIMIT):
                assert a.radio
                a.poll()
            assert not a.radio and a.last_msg[0] == "m_no_answer"
            fake.power = True

            # つないだ直後に通信が切れたら、中継を始めない
            a.relay_on_var.set(True)
            a.relay_port_var.set(ports[2])
            with mock.patch.object(Radio, "status", broken), mock.patch.object(a, "start_relay") as relay:
                assert not a.connect() and not a.radio and not relay.called
            a.finish_close()
        assert not errors, errors


if __name__ == "__main__":
    if "--selftest" in sys.argv:
        selftest()
    else:
        if "--catlog" in sys.argv:  # 調べるときだけ: 無線機とのやりとりを exe と同じフォルダの cat_log.txt に書く
            CAT_LOG = open(CAT_LOG_PATH, "a", encoding="utf-8")
            catlog(f"=== 起動 v{VERSION} ===")
        App().mainloop()
