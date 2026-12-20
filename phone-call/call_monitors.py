#!/usr/bin/env python3
"""通話しきい値モニタ (純粋ロジック、stdlib のみ)。

EchoMute / SilenceMonitor / ScoSilenceMonitor を test_call.py から移設。
"""

# 1音声フレーム長 (20ms)。EchoMute の再生終了見込み積み上げに使用。
FRAME_DURATION_S = 0.020


class EchoMute:
    """AI発話中+テール間、相手音声をLiveへ送らない (エコー自己応答防止)。

    SCO経路ではAI音声が相手側マイク/内部経路で戻り、Liveが自分の声に
    反応する自己応答ループが実通話で確認された。AI音声フレーム送信の
    たびに時刻を記録し、最後の送信から tail 秒間は入力をミュートする。
    代償: AI発話中の相手の割り込み (バージイン) は拾えない。
    """

    def __init__(self, tail=0.4, prebuffer=0.5):
        self.tail = tail
        self.prebuffer = prebuffer  # Pi側プリバッファ分の再生遅延見込み
        self.ai_playout_end = None  # AI音声の再生終了見込み時刻
        self.muted_frames = 0

    def note_ai_audio(self, t):
        # フレームは実時間より速く届くことがあるため、再生終了見込みを
        # フレーム数×20ms で積み上げる
        start = t + self.prebuffer
        if self.ai_playout_end is None or self.ai_playout_end < start:
            self.ai_playout_end = start
        self.ai_playout_end += FRAME_DURATION_S

    def should_mute(self, t):
        if self.ai_playout_end is not None and \
                t < self.ai_playout_end + self.tail:
            self.muted_frames += 1
            return True
        return False


class SilenceMonitor:
    """保留・無音の待ち時間上限 (純粋ロジック、モックテスト可能)。

    根拠: 店舗の保留は通常30〜60秒程度で戻る。povo通話料は30秒22円で
    無音のまま待つほど課金され、AUTO-STOPは5分。よって相手無音45秒で
    一度だけ声かけ (nudge)、75秒で丁寧に終了して切断する (hangup)。
    応答前 (呼び出し中・無言応答) は発信から90秒で切断する
    (携帯網の呼び出しは通常60秒前後で留守電/圏外案内に移るため)。
    """

    def __init__(self, nudge_after=45.0, hangup_after=75.0,
                 no_answer_after=90.0):
        self.nudge_after = nudge_after
        self.hangup_after = hangup_after
        self.no_answer_after = no_answer_after
        self.dial_at = None
        self.answered = False
        self.silence_start = None
        self.nudged = False

    def start(self, now):
        self.dial_at = now

    def note_answered(self, now):
        self.answered = True
        self.silence_start = now
        self.nudged = False

    def note_user_speech(self, now):
        if self.answered:
            self.silence_start = now
            self.nudged = False

    def note_ai_turn_done(self, now):
        # AIが言い終えた時点から相手の応答待ちを数える。
        # ただしnudge後のAI発話では数え直さない (無音75秒上限を守る)。
        if self.answered and not self.nudged:
            self.silence_start = now

    def update(self, now):
        if self.dial_at is None:
            return None
        if not self.answered:
            if now - self.dial_at >= self.no_answer_after:
                return "hangup_no_answer"
            return None
        if self.silence_start is None:
            return None
        silent = now - self.silence_start
        if silent >= self.hangup_after:
            return "hangup_silence"
        if silent >= self.nudge_after and not self.nudged:
            self.nudged = True
            return "nudge"
        return None


class ScoSilenceMonitor:
    """SCO無音の早期切断 (純粋ロジック、モックテスト可能)。

    根拠: 成功した4回目は発信1.6秒後にSCOノードが出現し呼出音が
    入った。6回目は残存ノードで呼出音すら入らずRMS 0〜1の完全無音
    のまま26秒続いた。offhook後10秒間、相手RMSピークがほぼ0
    (<20。呼出音・発話・環境音はいずれもこれを大きく超える) で
    ゲートも解放されなければ、SCOリンク不成立とみなして切断する。
    povo通話料は30秒単位なので、10秒で切れば1単位で済む。
    """

    def __init__(self, timeout=10.0, rms_threshold=20.0):
        self.timeout = timeout
        self.rms_threshold = rms_threshold
        self.offhook_at = None
        self.max_rms = 0.0
        self.fired = False

    def start(self, now):
        if self.offhook_at is None:
            self.offhook_at = now

    def note_frame(self, rms):
        if rms > self.max_rms:
            self.max_rms = rms

    def update(self, now, gate_released):
        if self.offhook_at is None or self.fired or gate_released:
            return None
        if self.max_rms >= self.rms_threshold:
            return None  # 呼出音/発話が入っている = SCOは生きている
        if now - self.offhook_at >= self.timeout:
            self.fired = True
            return "sco_silence"
        return None
