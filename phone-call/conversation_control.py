#!/usr/bin/env python3
"""会話制御: 待機ナレーション破棄 + フォールバック挨拶 (純粋ロジック)。

背景 (2026-12-20 store-call-5 / job=5):
相手の名乗りが「ここからファイルに」と崩れて認識され、AIは店舗名を
認識できず、無音待機すべきところを「相手が店舗名を名乗るまで待機
します」等の内部状態を音声で読み上げ続け、用件提示に進めなかった。

対策は3層:
  1. プロンプトに会話の台本と想定語彙を明記し、待機・内部状態の
     発話を禁止する (gemini_live.build_system_prompt)。
  2. クライアント側 NarrationFilter: AI音声をターン冒頭だけ保留し、
     出力文字起こしで待機ナレーションと判定したらターンごと破棄する。
     文字起こしが遅れた場合はタイムアウトで解放する (fail-open。
     無音通話を作らない)。
  3. GreetingFallbackMonitor: 相手応答後も挨拶が始まらなければ、
     テキスト指示で挨拶と用件提示へ進ませる。
"""
import threading

# 待機・内部状態の発話を示す強いマーカー。相手への通常発話
# (挨拶・用件・復唱・お礼・保留の声かけ) には現れない語に絞る。
# 「お待ちしております」は正当な声かけなので含めない。
NARRATION_MARKERS = (
    "待機します", "待機中", "待機して", "無音で待", "無音のまま",
    "名乗るまで", "名乗りがない", "名乗りが聞き取れ",
    "相手が店舗", "相手が名乗", "店舗名を名乗",
    "内部状態", "システムプロンプト", "指示に従", "ルールに従",
    "引き続き無音", "まだ店舗", "明確な名乗り",
)

# 正当な発話 (挨拶・用件・復唱等) を示すマーカー。これが先に現れた
# ターンは破棄しない。
LEGIT_MARKERS = (
    "AIアシスタントです", "お忙しいところ", "すみません",
    "もしもし", "お電話口", "ありがとうござい", "承知いたし",
    "確認させて", "確認のお電話", "失礼いたし", "かしこまり",
)


def classify_turn_text(text):
    """ターン冒頭の出力文字起こしを判定する。

    戻り値: "narration" / "legit" / None (判定材料不足)。
    括弧書きの独白 (「（…）」) は内部状態の読み上げとみなす。
    """
    t = (text or "").strip()
    if not t:
        return None
    legit_at = min((t.find(m) for m in LEGIT_MARKERS if m in t),
                   default=None)
    narr_at = min((t.find(m) for m in NARRATION_MARKERS if m in t),
                  default=None)
    if t.startswith(("（", "(")):
        narr_at = 0 if narr_at is None else min(narr_at, 0)
    if narr_at is not None and (legit_at is None or narr_at < legit_at):
        return "narration"
    if legit_at is not None:
        return "legit"
    # マーカーなしで十分な長さの通常発話は解放する
    if len(t) >= 8:
        return "legit"
    return None


class NarrationFilter:
    """AI音声のターン冒頭を保留し、待機ナレーションなら破棄する。

    音声フレームと出力文字起こしは到着順が前後する (job=5実測:
    1ターン目は音声が文字起こしより0.78秒先行、2・3ターン目は
    文字起こしが先行)。そのため判定が付くまで音声をバッファし、
    legit判定でまとめて解放、narration判定でターンごと破棄する。
    判定が付かないまま hold_timeout 秒経ったら解放する (fail-open)。
    保留はターン冒頭のみで、解放後は素通しする。
    """

    def __init__(self, hold_timeout=1.2):
        self._lock = threading.RLock()
        self.hold_timeout = hold_timeout
        self.state = "idle"        # idle / holding / playing / dropping
        self.buffer = bytearray()
        self.turn_text = ""
        self.hold_started_at = None
        self.dropped_turns = 0
        self.dropped_bytes = 0
        self.released_turns = 0
        self.timeout_releases = 0
        self.last_drop_text = None

    def _release(self):
        out = bytes(self.buffer)
        self.buffer = bytearray()
        self.state = "playing"
        self.released_turns += 1
        return [out] if out else []

    def _drop(self):
        self.dropped_bytes += len(self.buffer)
        self.buffer = bytearray()
        self.state = "dropping"
        self.dropped_turns += 1
        self.last_drop_text = self.turn_text
        return []

    def feed_audio(self, pcm, now):
        """AI音声PCMを入れ、相手へ送ってよいPCMのリストを返す。"""
        with self._lock:
            if self.state == "playing":
                return [pcm]
            if self.state == "dropping":
                self.dropped_bytes += len(pcm)
                return []
            if self.state == "idle":
                self.state = "holding"
                self.hold_started_at = now
                self.turn_text = ""
            self.buffer += pcm
            verdict = classify_turn_text(self.turn_text)
            if verdict == "narration":
                return self._drop()
            if verdict == "legit":
                return self._release()
            if now - self.hold_started_at >= self.hold_timeout:
                self.timeout_releases += 1
                return self._release()
            return []

    def feed_transcript(self, text, now):
        """出力文字起こしチャンクを入れ、解放できるPCMを返す。"""
        with self._lock:
            if self.state == "idle":
                # 文字起こしが音声より先に届く場合。ターン開始として扱う
                self.state = "holding"
                self.hold_started_at = now
                self.turn_text = ""
            self.turn_text += text or ""
            if self.state != "holding":
                return []
            verdict = classify_turn_text(self.turn_text)
            if verdict == "narration":
                return self._drop()
            if verdict == "legit":
                return self._release()
            return []

    def update(self, now):
        """タイムアウト解放の定期確認。"""
        with self._lock:
            if self.state == "holding" and self.hold_started_at is not None \
                    and now - self.hold_started_at >= self.hold_timeout:
                self.timeout_releases += 1
                return self._release()
            return []

    def turn_complete(self, now):
        """ターン終了。保留分は判定して解放/破棄し、次ターンに備える。"""
        with self._lock:
            out = []
            if self.state == "holding":
                if classify_turn_text(self.turn_text) == "narration":
                    out = self._drop()
                else:
                    out = self._release()
            self.state = "idle"
            self.buffer = bytearray()
            self.turn_text = ""
            self.hold_started_at = None
            return out

    def stats(self):
        with self._lock:
            return {"dropped_turns": self.dropped_turns,
                    "dropped_bytes": self.dropped_bytes,
                    "released_turns": self.released_turns,
                    "timeout_releases": self.timeout_releases,
                    "last_drop_text": self.last_drop_text}


class GreetingFallbackMonitor:
    """名乗り認識に失敗しても挨拶へ進ませるための監視 (純粋ロジック)。

    根拠: 正常時は相手発話終了から約0.8〜1.4秒でAI挨拶が始まる
    (遅延実験・job=5実測)。ゲート解放 (相手第一声検出) から7秒、
    かつ相手の最後の発話活動から4秒経っても正当なAI発話が
    解放されていなければ、名乗り待ちで止まっているとみなして
    テキスト指示を送る。相手が長く話している間は期限を延ばす。
    指示後も挨拶が始まらなければ、さらに8秒後にもう一度だけ送る。
    """

    def __init__(self, after_gate=7.0, after_speech=4.0,
                 retry_after=8.0, max_fires=2):
        self.after_gate = after_gate
        self.after_speech = after_speech
        self.retry_after = retry_after
        self.max_fires = max_fires
        self.gate_at = None
        self.last_speech_at = None
        self.greeting_started = False
        self.fires = 0
        self.last_fire_at = None

    def note_gate_released(self, now):
        if self.gate_at is None:
            self.gate_at = now
            self.last_speech_at = now

    def note_user_speech(self, now):
        if self.gate_at is not None:
            self.last_speech_at = now

    def note_greeting_started(self, now):
        self.greeting_started = True

    def update(self, now):
        if self.gate_at is None or self.greeting_started:
            return None
        if self.fires >= self.max_fires:
            return None
        if self.last_fire_at is not None:
            if now - self.last_fire_at < self.retry_after:
                return None
        else:
            if now - self.gate_at < self.after_gate:
                return None
            if self.last_speech_at is not None and \
                    now - self.last_speech_at < self.after_speech:
                return None
        self.fires += 1
        self.last_fire_at = now
        return "fallback_greeting"


FALLBACK_INSTRUCTION = (
    "相手はすでに応答しています。店舗名の名乗りが聞き取れたかどうか"
    "に関わらず、今すぐ挨拶と用件を述べてください。"
    "待機中であることや内部の判断は発話しないでください。")


# ---- 会話段階判定 (台本のどこまで進んだか) ----
# job=6: 挨拶途中でLive切断しても「会話成立」でdoneになった。
# 段階を明示的に追い、用件提示と復唱到達を完了条件にする。
PURPOSE_MARKERS = ("在庫", "値段", "価格", "お値段", "教えていただけ",
                   "確認させて", "聞き取りやすい", "遅延は気になり")
REPEAT_MARKERS = ("ですね", "承知いたし", "かしこまり", "分かりました",
                  "わかりました")
CLOSING_MARKERS = ("ありがとうございました", "失礼いたします",
                   "失礼します", "テストを終了")
DECLINE_MARKERS = ("お断り", "対応できません", "対応いたしかね",
                   "AIとは", "AIとの通話は", "お答えできません")
VOICEMAIL_MARKERS = ("留守番電話", "留守電", "メッセージをどうぞ",
                     "発信音の後", "おかけ直しください")


class ConversationStageTracker:
    """文字起こしから台本の段階遷移を判定する (純粋ロジック)。

    段階: waiting -> greeting -> purpose -> answer
          -> repeat -> closing / declined / voicemail
    purpose_completed: 用件提示後に相手回答があり、復唱/確認まで
    到達した場合、または相手が断った/留守電だった場合 (正当な結末)。
    """

    def __init__(self):
        self.stage = "waiting"
        self.transitions = []   # (t, stage)
        self.purpose_at = None
        self.answer_at = None
        self.repeat_at = None
        self.outcome = None     # completed / declined / voicemail

    def _set(self, stage, now):
        if stage != self.stage:
            self.stage = stage
            self.transitions.append((round(now, 2), stage))
            return True
        return False

    def note_gate_released(self, now):
        if self.stage == "waiting":
            return self._set("greeting", now)
        return False

    def feed(self, who, text, now):
        """文字起こし1件を入れ、段階が変わったら新段階を返す。"""
        t = (text or "").strip()
        if not t:
            return None
        changed = None
        if who == "user":
            if any(m in t for m in VOICEMAIL_MARKERS):
                self.outcome = "voicemail"
                changed = "voicemail" if self._set("voicemail", now) else changed
            elif any(m in t for m in DECLINE_MARKERS):
                self.outcome = "declined"
                changed = "declined" if self._set("declined", now) else changed
            elif self.purpose_at is not None and self.answer_at is None \
                    and len(t) >= 2:
                self.answer_at = now
                changed = "answer" if self._set("answer", now) else changed
            elif self.stage == "waiting":
                changed = "greeting" if self._set("greeting", now) else changed
        elif who == "ai":
            if self.purpose_at is None and \
                    any(m in t for m in PURPOSE_MARKERS):
                self.purpose_at = now
                changed = "purpose" if self._set("purpose", now) else changed
            elif self.answer_at is not None and self.repeat_at is None and \
                    any(m in t for m in REPEAT_MARKERS + CLOSING_MARKERS):
                self.repeat_at = now
                changed = "repeat" if self._set("repeat", now) else changed
            if any(m in t for m in CLOSING_MARKERS) and \
                    self.stage not in ("declined", "voicemail"):
                if self._set("closing", now):
                    changed = "closing"
        return changed

    def purpose_completed(self):
        if self.outcome in ("declined", "voicemail"):
            return True
        return bool(self.purpose_at is not None
                    and self.answer_at is not None
                    and self.repeat_at is not None)

    def summary(self):
        return {"stage": self.stage, "outcome": self.outcome,
                "purpose_completed": self.purpose_completed(),
                "purpose_at_s": self.purpose_at,
                "answer_at_s": self.answer_at,
                "repeat_at_s": self.repeat_at,
                "transitions": self.transitions}
