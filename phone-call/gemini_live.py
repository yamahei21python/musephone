#!/usr/bin/env python3
"""Gemini Live クライアント (VM側, Phase 1.5)

- 音声: 入力 PCM 16kHz s16le / 出力 PCM 24kHz s16le (Live API 仕様)。
  Pi側 16kHz 統一のため、出力は VM 側で 24k->16k に落として中継へ渡す。
- 認証: 環境変数等で渡すAPIキー (x-goog-api-key ヘッダ)。
  鍵そのものはコード・ファイル・ログに一切出さない。
- 2026-12-20 訂正: モデル一覧は既定50件でページングされており、
  pageSize=200 では75件中 Live 系 (native-audio / gemini-3.8-live 等)
  が存在する。2026-12-20 実接続検証済み (RealLiveClient、TEST-REPORT参照)。
- AUTO-STOP: 通話上限 300秒でセッション側から切断する (SessionController)。
"""
import base64
import json
import re
import struct
import sys
import threading
import time

sys.path.insert(0, "/opt/muse/skills/custom-connector-setup/bin")

LIVE_HOST = "generativelanguage.googleapis.com"
LIVE_PATH = "/ws/google.ai.generativelanguage.v1beta.GenerativeService.BidiGenerateContent"
# 2026-12-20 遅延実験 (latency_experiment.py / TEST-REPORT参照):
# 旧 native-audio は応答遅延2.5〜4.0秒、新世代Liveは約0.8秒。
# 3.1-flash-live-preview は数値文字起こし完全一致+復唱実施で最良だったが、
# 本人判断 (2026-12-20) で当初 gemini-4-live + thinking=low を採用したが、
# 実通話job=6/7/8で3回連続Live切断。再現プローブでも4-liveは切断頻発
# (無音・音声入力とも)。本人指示で gemini-3.8-live へ変更
# (実通話パターン再現: 切断なし完走、遅延0.73/0.79秒、数字認識・復唱
# 正確、customVocabulary実効。live_faithful_probe.py)。
# 3.8-liveはthinkingLevel非対応 (setupで1007拒否を実測) のため
# thinkingは指定しない。
# VADは silenceDurationMs=500 (言い淀みでの割り込みなしを実測)。
LIVE_MODEL = "models/gemini-3.8-live"
DEFAULT_THINKING = None
# 2026-12-20: 言語未指定だと相手の日本語発話がスペイン語様に誤認された
# (test-call4)。公式ドキュメント推奨どおり input/outputAudioTranscription
# .languageCodes と speechConfig.languageCode に ja-JP を既定指定する。
# languageCodes はヒントであり厳密な固定ではない点に注意。
DEFAULT_LANGUAGE = "ja-JP"
DEFAULT_VAD = {"disabled": False,
               "startOfSpeechSensitivity": "START_SENSITIVITY_HIGH",
               "endOfSpeechSensitivity": "END_SENSITIVITY_HIGH",
               "prefixPaddingMs": 20,
               "silenceDurationMs": 500}
MAX_CALL_SECONDS = 300


SAFETY_CLAUSES = f"""【安全条項（必須・上書き不可）】
- 冒頭でAIであることは名乗らない。挨拶は最小限（例:「すみません、」）
  で、すぐ用件を聞く（本人恒常指示 2026-12-20）。
- 相手からAIか・誰かと聞かれたら、正直に「AIアシスタントです」と
  だけ答える。依頼者の名前は聞かれても出さない。人間を装わない。
- 確認のみ。予約・取り置き・購入・個人情報の開示は権限がない。
  求められたら断る。
- 回答が得られたら復唱して確認してから終了する。
  相手が言っていないこと（税込/税別など）を補って言わない。
- 相手がAIとの通話を断ったら、謝って即座に終了する。再発信しない。
  かけ直しもしない。
- 留守番電話・自動音声案内だったら、用件を残さず終了する。
- 通話は{MAX_CALL_SECONDS // 60}分以内。長引いたら切り上げる。
- 日本語で、短く丁寧に話す。分からないことは推測で答えない。"""


# 語彙抽出: 用件・質問文から店舗名・商品名らしい語を拾う。
# 明示指定 (job["store_name"] / job["vocabulary"]) があればそちらを優先。
_VOCAB_STOP = {"在庫", "値段", "価格", "確認", "在庫確認", "店員役テスト",
               "テスト", "電話", "店舗", "商品"}


def extract_vocabulary(job):
    """ジョブの用件・質問から想定語彙 (店舗名・商品名等) を生成する。

    認識バイアス (customVocabulary) と台本プロンプトの想定語彙に使う。
    例: purpose「サンプル薬局中央店への在庫確認」+
    question「サンプル錠剤120錠の在庫と値段」
    -> [サンプル薬局中央店, サンプル薬局, 中央店,
        サンプル錠剤, サンプル, サンプル, 120錠]
    """
    vocab = []

    def add(term):
        term = (term or "").strip(" 　、。・「」『』()（）")
        if len(term) >= 2 and term not in _VOCAB_STOP and term not in vocab:
            vocab.append(term)

    add(job.get("store_name"))
    for term in job.get("vocabulary") or []:
        add(term)
    texts = [job.get("purpose") or ""] + list(job.get("questions") or [])
    for text in texts:
        # 店舗名: 「○○店」
        for m in re.finditer(r"([ァ-ヶー一-龠々A-Za-z0-9]{2,}店)", text):
            add(m.group(1))
            # カタカナ部分 (チェーン名) と漢字部分 (地名+店) も分けて入れる
            for part in re.findall(r"[ァ-ヶー]{3,}|[一-龠々]{2,}店", m.group(1)):
                add(part)
        # 商品名: カタカナ列 + 後続の漢字・数字単位 (例 サンプル錠剤120錠)
        for m in re.finditer(
                r"([ァ-ヶー]{3,})([一-龠々]{0,4})(\d+\s*[錠個本枚台円])?", text):
            add(m.group(1) + m.group(2))
            add(m.group(1))
            # 先頭のカタカナ語幹 (サンプル -> サンプル は
            # 機械的には切れないため、4文字以上の接頭辞も候補に入れる)
            if len(m.group(1)) >= 6:
                add(m.group(1)[:4])
            if m.group(3):
                add(m.group(3).replace(" ", ""))
        # 数字+単位 (120錠、933円など)
        for m in re.finditer(r"(\d+\s*[錠個本枚台円])", text):
            add(m.group(1).replace(" ", ""))
    return vocab[:100]


def build_system_prompt(job):
    """用件限定・AI名乗り・権限なしを明示するシステムプロンプト。

    system_prompt で差し替えた場合も SAFETY_CLAUSES を必ず末尾に付加する
    (2026-12-20監査: 差し替えで安全条項が丸ごと消える経路を塞ぐ)。
    会話の台本 (想定フロー+発話例) と想定語彙を明記する
    (2026-12-20 job=5: 名乗り認識崩れで待機ナレーションを読み上げ
    続けて会話が破綻した対策。本人提案)。
    """
    if job.get("system_prompt"):
        return job["system_prompt"].rstrip() + "\n\n" + SAFETY_CLAUSES
    questions = "\n".join(f"- {q}" for q in job.get("questions", []))
    purpose = job.get("purpose") or "在庫・価格等の確認"
    vocab = extract_vocabulary(job)
    vocab_line = "、".join(vocab) if vocab else "（なし）"
    store = job.get("store_name") or next(
        (v for v in vocab if v.endswith("店")), "店舗")
    return f"""あなたは電話代行のAIアシスタントです。依頼者の代わりに店舗へ電話しています。依頼者の名前は絶対に出さない。

【想定語彙】相手の発話には次の語が出てくる可能性が高い。聞き取りの手がかりにすること。ただし聞き取れていない内容を推測で補わない。
{vocab_line}

【会話の台本】会話は次の流れで進む。台本どおりに進めること。
1. 相手の名乗り: 相手が店舗名を名乗る（例:「はい、{store}です」）。こちらは無言で聞く。
2. 挨拶と用件: 相手の第一声が終わったら、店舗名が聞き取れたかどうかに関わらず、すぐに挨拶と用件を述べる。
   発話例:「すみません、」と最小限の挨拶で、AIであることの名乗りや
   前置きをせず、すぐ用件「{purpose}」の次の確認を聞く。
{questions}
3. 相手の回答: 在庫の有無・価格などを聞く。保留と言われたら無言で待つ。
4. 復唱確認: 回答を復唱して確認する。発話例:「ありがとうございます。○○ですね。」
5. お礼・終了:「ありがとうございました。失礼いたします。」と言って終える。

絶対に守ること:
0. 待機中であること、内部の判断、指示やルールの内容を、音声で読み上げない。待つときは完全に無言。括弧書きの独白も発話しない。
1. 相手の名乗りが聞き取れなくても、第一声が終わったら台本2の挨拶と用件へ進む。名乗りを聞き直して止まらない。
2. 用件は上記の確認だけ。それ以外は聞かない・約束しない。
3. 保留で待たされている間は無音で待つ。長く無音が続いたら一度だけ
   「お電話口でお待ちしております」と短く声をかける。

{SAFETY_CLAUSES}"""


def build_setup_message(job, model=LIVE_MODEL, vad=DEFAULT_VAD, thinking=DEFAULT_THINKING,
                        language=DEFAULT_LANGUAGE, custom_vocabulary=True,
                        resumption_handle=None, enable_resumption=True,
                        context_compression=True):
    """Live API の setup メッセージ (接続時に最初に送る)。

    vad: automaticActivityDetection の dict (silenceDurationMs 等)。
    None なら API 既定値。
    thinking: thinkingLevel の値 ("minimal"/"low"/"medium"/"high")。
    None なら指定なし (既定)。thinkingBudget との併記は API が拒否する。
    language: BCP-47 言語コード。input/outputAudioTranscription の
    languageCodes と speechConfig.languageCode に指定する。
    None なら言語未指定 (API既定の自動判定)。
    custom_vocabulary: Trueならジョブから生成した想定語彙を
    inputAudioTranscription.customVocabulary に入れて認識バイアスを
    かける (最大1000語、公式は100語以下推奨)。gemini-3.8-liveでの
    実効性は live_faithful_probe.py の再現プローブで確認済み。
    enable_resumption: setup.sessionResumption を付け、サーバから
    sessionResumptionUpdate (newHandle/resumable) を受け取る。公式仕様:
    切断時に最新handleを次接続のsetup.sessionResumption.handleへ渡すと
    会話文脈を引き継いで再開できる (handleは終了後2時間有効)。
    resumption_handle: 再開時に渡すhandle (新規はNone)。
    context_compression: Trueならsetup.contextWindowCompression
    (slidingWindow) を付け、長時間接続時のコンテキスト肥大を抑える。
    """
    gen_cfg = {"responseModalities": ["AUDIO"]}
    if thinking is not None:
        gen_cfg["thinkingConfig"] = {"thinkingLevel": thinking}
    if language is not None:
        gen_cfg["speechConfig"] = {"languageCode": language}
    transcription = {"languageCodes": [language]} if language is not None else {}
    input_transcription = dict(transcription)
    if custom_vocabulary:
        vocab = extract_vocabulary(job)
        if vocab:
            input_transcription["customVocabulary"] = vocab
    setup = {
        "model": model,
        "generationConfig": gen_cfg,
        "systemInstruction": {"parts": [{"text": build_system_prompt(job)}]},
        "inputAudioTranscription": input_transcription,
        "outputAudioTranscription": dict(transcription),
    }
    if vad is not None:
        setup["realtimeInputConfig"] = {"automaticActivityDetection": vad}
    if enable_resumption:
        setup["sessionResumption"] = {"handle": resumption_handle}
    if context_compression:
        setup["contextWindowCompression"] = {"slidingWindow": {}}
    return {"setup": setup}


def build_audio_message(pcm16k: bytes):
    return {"realtimeInput": {"audio": {
        "data": base64.b64encode(pcm16k).decode(),
        "mimeType": "audio/pcm;rate=16000",
    }}}


def parse_server_message(msg: dict):
    """サーバーメッセージ -> (pcm24k or None, transcript or None, turn_complete)"""
    sc = msg.get("serverContent") or {}
    pcm = None
    for part in (sc.get("modelTurn") or {}).get("parts", []):
        inline = part.get("inlineData") or {}
        if inline.get("data"):
            pcm = base64.b64decode(inline["data"])
    transcript = None
    for key in ("inputTranscription", "outputTranscription"):
        t = (sc.get(key) or {}).get("text")
        if t:
            transcript = (key, t)
    return pcm, transcript, bool(sc.get("turnComplete"))


def resample_24k_to_16k(pcm24: bytes) -> bytes:
    """単純な線形補間で 24kHz -> 16kHz (電話音質では十分)。"""
    n = len(pcm24) // 2
    if n == 0:
        return b""
    src = struct.unpack(f"<{n}h", pcm24[:n * 2])
    out_n = n * 2 // 3
    out = []
    for i in range(out_n):
        pos = i * 1.5
        j = int(pos)
        frac = pos - j
        a = src[j]
        b = src[j + 1] if j + 1 < n else a
        out.append(int(a + (b - a) * frac))
    return struct.pack(f"<{len(out)}h", *out)


class MockLiveClient:
    """配線テスト用モック。入力音声の長さに応じて応答トーンと文字起こしを返す。"""

    def __init__(self, job):
        self.job = job
        self.setup = build_setup_message(job)
        self.received_bytes = 0
        self.transcript = []

    def connect(self):
        return {"setupComplete": {}}

    def send_audio(self, pcm16k: bytes):
        self.received_bytes += len(pcm16k)

    def recv_response(self):
        """入力 1 秒分ごとに、応答音声 (24kHz トーン 0.5秒) を 1 つ返す想定の簡易版。"""
        import math
        samples = [int(8000 * math.sin(2 * math.pi * 440 * i / 24000))
                   for i in range(12000)]
        pcm24 = struct.pack(f"<{len(samples)}h", *samples)
        text = "（モック応答）はい、在庫ございます。"
        self.transcript.append(("outputTranscription", text))
        return pcm24, text, True

    def close(self):
        pass


class LiveConnectionClosed(ConnectionError):
    """Live接続切断。close_infoに切断の詳細 (code/reason/経過等) を持つ。"""

    def __init__(self, message, close_info=None):
        super().__init__(message)
        self.close_info = close_info or {}


def mask_handle(handle):
    """resumption handleをログ用にマスクする (末尾4文字のみ)。"""
    if not handle:
        return None
    return "***" + str(handle)[-4:]


class RealLiveClient:
    """実 Live API 接続 (stdlib のみ、websockets ライブラリ不要)。

    経路: https_proxy へ HTTP CONNECT → TLS → WebSocket ハンドシェイク。
    認証は環境変数 GEMINI_API_KEY を x-goog-api-key ヘッダに載せる。
    ヘッダ値をログに出さないこと。
    """

    def __init__(self, job, model=LIVE_MODEL, vad=DEFAULT_VAD, thinking=DEFAULT_THINKING,
                 language=DEFAULT_LANGUAGE, custom_vocabulary=True,
                 resumption_handle=None):
        self.job = job
        self.model = model
        self.resumption_handle = resumption_handle
        self.resumable = False
        self.setup = build_setup_message(
            job, model, vad=vad, thinking=thinking, language=language,
            custom_vocabulary=custom_vocabulary,
            resumption_handle=resumption_handle)
        self.sock = None
        self._buf = b""
        # setupComplete受信までは音声等を一切送らない。発信前にSCOノードが
        # 残っていると音声フレームが流れ続け、接続中スレッドがsetupより
        # 先にrealtimeInputを送ってサーバにclose 1007
        # "First message in the stream must be a setup message" で切られる
        # (2026-12-20 store-call-1、setup_probe.py race2で再現)。
        self.ready = False
        self.close_info = None
        # SSLソケットの送受信は別スレッドから同時に行われるため
        # 1本のRLockで直列化する。RLockなのは受信ループ内の
        # ping->pong 送信 (同一スレッド再入) を許すため。
        self._io_lock = threading.RLock()
        self._send_lock = self._io_lock
        self._frag_payload = b""
        # 切断切り分け用: 接続時刻・受信数・最終メッセージ種別・goAway
        self.connected_at = None
        self.messages_received = 0
        self.last_message_kinds = []
        self.last_message_at = None
        self.goaway = None

    def _auth_header(self):
        import os
        if os.environ.get("MUSEPHONE_GEMINI_SURROGATE"):
            # ローカル運用適応: surrogate経路 (鍵はプロセス内に現れない)。
            # dynamic_credentials は運用環境側モジュールで、repoには含めない。
            import urllib.request
            from dynamic_credentials import add_surrogate_to_request
            req = urllib.request.Request(f"https://{LIVE_HOST}/")
            add_surrogate_to_request(
                req, "custom.gemini", allowed_hosts=[LIVE_HOST])
            for k, v in req.headers.items():
                if k.lower() == "x-goog-api-key":
                    return v
            raise RuntimeError("surrogate header not attached")
        key = os.environ.get("GEMINI_API_KEY")
        if not key:
            raise RuntimeError("GEMINI_API_KEY is not set")
        return key

    # ---- transport ----
    def _open_tls(self, timeout):
        import os
        import socket
        import ssl
        import urllib.parse
        proxy = os.environ.get("https_proxy") or os.environ.get("HTTPS_PROXY")
        if proxy:
            p = urllib.parse.urlparse(proxy)
            raw = socket.create_connection((p.hostname, p.port or 8080), timeout)
            req = (f"CONNECT {LIVE_HOST}:443 HTTP/1.1\r\n"
                   f"Host: {LIVE_HOST}:443\r\n\r\n").encode()
            raw.sendall(req)
            resp = b""
            while b"\r\n\r\n" not in resp:
                chunk = raw.recv(4096)
                if not chunk:
                    break
                resp += chunk
            status = resp.split(b"\r\n", 1)[0].decode("iso-8859-1", "replace")
            if " 200" not in status:
                raw.close()
                raise ConnectionError(f"proxy CONNECT failed: {status}")
            # CONNECT応答の余りは通常無いが、あればTLS前に捨てられないので保持
            self._buf = resp.split(b"\r\n\r\n", 1)[1]
            if self._buf:
                raise ConnectionError("unexpected bytes after CONNECT response")
        else:
            raw = socket.create_connection((LIVE_HOST, 443), timeout)
        ctx = ssl.create_default_context()
        return ctx.wrap_socket(raw, server_hostname=LIVE_HOST)

    def _close_snapshot(self, kind, code=None, reason=""):
        """切断時点の状態を切り分け用にまとめる (handleはマスク)。"""
        now = time.monotonic()
        return {
            "kind": kind, "code": code, "reason": reason,
            "connected_s": (round(now - self.connected_at, 2)
                            if self.connected_at else None),
            "messages_received": self.messages_received,
            "last_message_kinds": list(self.last_message_kinds),
            "since_last_message_s": (round(now - self.last_message_at, 2)
                                     if self.last_message_at else None),
            "goaway": self.goaway,
            "resumable": self.resumable,
            "resumption_handle": mask_handle(self.resumption_handle),
        }

    def note_server_message(self, msg):
        """受信メッセージから再開handle・goAway・統計を更新する。

        sessionResumptionUpdate: resumable=TrueかつnewHandle非空の
        ときだけ最新handleを上書きする (公式仕様。生成途中は
        resumable=Falseで空handleが来る)。
        """
        self.messages_received += 1
        self.last_message_at = time.monotonic()
        self.last_message_kinds = list(msg.keys())
        upd = msg.get("sessionResumptionUpdate")
        if upd is not None:
            self.resumable = bool(upd.get("resumable"))
            if self.resumable and upd.get("newHandle"):
                self.resumption_handle = upd["newHandle"]
        if msg.get("goAway") is not None:
            self.goaway = msg["goAway"]
        return upd

    def _read_exact(self, n):
        with self._io_lock:
            while len(self._buf) < n:
                chunk = self.sock.recv(65536)
                if not chunk:
                    raise ConnectionError("connection closed by server")
                self._buf += chunk
            out, self._buf = self._buf[:n], self._buf[n:]
            return out

    def _read_until(self, marker):
        with self._io_lock:
            while marker not in self._buf:
                chunk = self.sock.recv(65536)
                if not chunk:
                    raise ConnectionError("connection closed during handshake")
                self._buf += chunk
            idx = self._buf.index(marker) + len(marker)
            out, self._buf = self._buf[:idx], self._buf[idx:]
            return out

    # ---- websocket framing (RFC6455 client) ----
    def _send_frame(self, opcode, payload: bytes):
        import os
        mask = os.urandom(4)
        header = bytes([0x80 | opcode])
        n = len(payload)
        if n < 126:
            header += bytes([0x80 | n])
        elif n < 65536:
            header += bytes([0x80 | 126]) + struct.pack(">H", n)
        else:
            header += bytes([0x80 | 127]) + struct.pack(">Q", n)
        masked = bytes(b ^ mask[i % 4] for i, b in enumerate(payload))
        with self._io_lock:
            self.sock.sendall(header + mask + masked)

    def _try_take_frame(self):
        """self._buf 先頭の1フレームを解析する。

        フレーム全体が揃っていなければ None を返し、self._buf を一切
        消費しない (タイムアウトで中断しても次回そのまま再開できる)。
        揃っていれば (fin, opcode, data) を返し1フレーム分消費する。
        """
        buf = self._buf
        if len(buf) < 2:
            return None
        b0, b1 = buf[0], buf[1]
        fin = bool(b0 & 0x80)
        opcode = b0 & 0x0F
        masked = bool(b1 & 0x80)
        n = b1 & 0x7F
        pos = 2
        if n == 126:
            if len(buf) < pos + 2:
                return None
            n = struct.unpack(">H", buf[pos:pos + 2])[0]
            pos += 2
        elif n == 127:
            if len(buf) < pos + 8:
                return None
            n = struct.unpack(">Q", buf[pos:pos + 8])[0]
            pos += 8
        mask = None
        if masked:
            if len(buf) < pos + 4:
                return None
            mask = buf[pos:pos + 4]
            pos += 4
        if len(buf) < pos + n:
            return None
        data = buf[pos:pos + n]
        if mask:
            data = bytes(b ^ mask[i % 4] for i, b in enumerate(data))
        self._buf = buf[pos + n:]
        return fin, opcode, data

    def _fill_buf(self):
        """ソケットから1回recvしてバッファに追加する (既存のソケットtimeout準拠)。"""
        chunk = self.sock.recv(65536)
        if not chunk:
            raise ConnectionError("connection closed by server")
        self._buf += chunk

    def _recv_frame(self):
        """1メッセージ分を返す (断片化・ping対応)。closeなら None。"""
        payload = b""
        while True:
            with self._io_lock:
                frame = self._try_take_frame()
                if frame is None:
                    self._fill_buf()
                    continue
                fin, opcode, data = frame
                if opcode == 0x9:      # ping -> pong
                    self._send_frame(0xA, data)
                    continue
                if opcode == 0x8:      # close
                    code = struct.unpack(">H", data[:2])[0] if len(data) >= 2 else None
                    reason = (data[2:].decode("utf-8", "replace")
                              if len(data) > 2 else "")
                    self.close_info = self._close_snapshot(
                        "ws_close_frame", code=code, reason=reason[:500])
                    self.ready = False
                    return None
                payload += data
                if fin:
                    return payload

    # ---- public API ----
    def connect(self, timeout=20):
        import hashlib
        import os
        self.sock = self._open_tls(timeout)
        self.sock.settimeout(timeout)
        key = base64.b64encode(os.urandom(16)).decode()
        lines = [
            f"GET {LIVE_PATH} HTTP/1.1",
            f"Host: {LIVE_HOST}",
            "Upgrade: websocket",
            "Connection: Upgrade",
            f"Sec-WebSocket-Key: {key}",
            "Sec-WebSocket-Version: 13",
            f"x-goog-api-key: {self._auth_header()}",
            "", "",
        ]
        with self._io_lock:
            self.sock.sendall("\r\n".join(lines).encode())
        head = self._read_until(b"\r\n\r\n").decode("iso-8859-1", "replace")
        status = head.split("\r\n", 1)[0]
        if " 101" not in status:
            body = self._buf.decode("utf-8", "replace")[:500]
            self.close()
            raise ConnectionError(f"WS handshake failed: {status} {body}")
        accept = base64.b64encode(hashlib.sha1(
            (key + "258EAFA5-E914-47DA-95CA-C5AB0DC85B11").encode()).digest()).decode()
        if accept not in head:
            self.close()
            raise ConnectionError("WS handshake: bad Sec-WebSocket-Accept")
        self._send_frame(0x1, json.dumps(self.setup).encode())
        msg = self.recv_json(timeout=timeout)
        if msg:
            self.note_server_message(msg)
        if not msg or "setupComplete" not in msg:
            close = self.close_info
            self.close()
            raise ConnectionError(
                f"setup not completed: {json.dumps(msg)[:500]} close={close}")
        self.ready = True
        self.connected_at = time.monotonic()
        return msg

    def send_json(self, obj):
        if not self.ready:
            raise ConnectionError("Live setup not completed yet")
        self._send_frame(0x1, json.dumps(obj).encode())

    def recv_json(self, timeout=None):
        """1メッセージ受信してJSONを返す。closeフレームなら None。

        受信は最大0.05秒のsliceでロックを解放しながら行うため、
        別スレッドの _send_frame が割り込める。タイムアウトしても
        受信バッファは保持され、次回呼び出しで再開できる。
        """
        import socket
        try:
            orig_timeout = self.sock.gettimeout()
        except Exception:
            orig_timeout = None
        if timeout is not None:
            deadline = time.monotonic() + timeout
        else:
            deadline = (None if orig_timeout is None
                        else time.monotonic() + orig_timeout)
        payload = None
        try:
            while payload is None:
                with self._io_lock:
                    frame = self._try_take_frame()
                    if frame is not None:
                        fin, opcode, data = frame
                        if opcode == 0x9:      # ping -> pong (RLock再入)
                            self._send_frame(0xA, data)
                            continue
                        if opcode == 0x8:      # close
                            code = (struct.unpack(">H", data[:2])[0]
                                    if len(data) >= 2 else None)
                            reason = (data[2:].decode("utf-8", "replace")
                                      if len(data) > 2 else "")
                            self.close_info = self._close_snapshot(
                                "ws_close_frame", code=code, reason=reason[:500])
                            self.ready = False
                            self._frag_payload = b""
                            return None
                        self._frag_payload += data
                        if fin:
                            payload = self._frag_payload
                            self._frag_payload = b""
                        continue
                    if deadline is not None:
                        remaining = deadline - time.monotonic()
                        if remaining <= 0:
                            raise socket.timeout("timed out")
                        slice_s = min(0.05, remaining)
                    else:
                        slice_s = 0.05
                    try:
                        self.sock.settimeout(slice_s)
                        chunk = self.sock.recv(65536)
                    except (socket.timeout, TimeoutError):
                        chunk = None
                    else:
                        if not chunk:
                            raise ConnectionError("connection closed by server")
                        self._buf += chunk
                if chunk is None and deadline is not None:
                    if time.monotonic() >= deadline:
                        raise socket.timeout("timed out")
        finally:
            with self._io_lock:
                try:
                    self.sock.settimeout(orig_timeout)
                except Exception:
                    pass
        msg = json.loads(payload.decode("utf-8"))
        self.note_server_message(msg)
        return msg

    def send_audio(self, pcm16k: bytes):
        self.received_bytes += len(pcm16k)

    def recv_response(self):
        """入力 1 秒分ごとに、応答音声 (24kHz トーン 0.5秒) を 1 つ返す想定の簡易版。"""
        import math
        samples = [int(8000 * math.sin(2 * math.pi * 440 * i / 24000))
                   for i in range(12000)]
        pcm24 = struct.pack(f"<{len(samples)}h", *samples)
        text = "（モック応答）はい、在庫ございます。"
        self.transcript.append(("outputTranscription", text))
        return pcm24, text, True

    def close(self):
        pass


class LiveConnectionClosed(ConnectionError):
    """Live接続切断。close_infoに切断の詳細 (code/reason/経過等) を持つ。"""

    def __init__(self, message, close_info=None):
        super().__init__(message)
        self.close_info = close_info or {}


def mask_handle(handle):
    """resumption handleをログ用にマスクする (末尾4文字のみ)。"""
    if not handle:
        return None
    return "***" + str(handle)[-4:]


class RealLiveClient:
    """実 Live API 接続 (stdlib のみ、websockets ライブラリ不要)。

    経路: https_proxy へ HTTP CONNECT → TLS → WebSocket ハンドシェイク。
    認証は環境変数 GEMINI_API_KEY を x-goog-api-key ヘッダに載せる。
    ヘッダ値をログに出さないこと。
    """

    def __init__(self, job, model=LIVE_MODEL, vad=DEFAULT_VAD, thinking=DEFAULT_THINKING,
                 language=DEFAULT_LANGUAGE, custom_vocabulary=True,
                 resumption_handle=None):
        self.job = job
        self.model = model
        self.resumption_handle = resumption_handle
        self.resumable = False
        self.setup = build_setup_message(
            job, model, vad=vad, thinking=thinking, language=language,
            custom_vocabulary=custom_vocabulary,
            resumption_handle=resumption_handle)
        self.sock = None
        self._buf = b""
        # setupComplete受信までは音声等を一切送らない。発信前にSCOノードが
        # 残っていると音声フレームが流れ続け、接続中スレッドがsetupより
        # 先にrealtimeInputを送ってサーバにclose 1007
        # "First message in the stream must be a setup message" で切られる
        # (2026-12-20 store-call-1、setup_probe.py race2で再現)。
        self.ready = False
        self.close_info = None
        # SSLソケットの送受信は別スレッドから同時に行われるため
        # 1本のRLockで直列化する。RLockなのは受信ループ内の
        # ping->pong 送信 (同一スレッド再入) を許すため。
        self._io_lock = threading.RLock()
        self._send_lock = self._io_lock
        self._frag_payload = b""
        # 切断切り分け用: 接続時刻・受信数・最終メッセージ種別・goAway
        self.connected_at = None
        self.messages_received = 0
        self.last_message_kinds = []
        self.last_message_at = None
        self.goaway = None

    def _auth_header(self):
        import os
        if os.environ.get("MUSEPHONE_GEMINI_SURROGATE"):
            # ローカル運用適応: surrogate経路 (鍵はプロセス内に現れない)。
            # dynamic_credentials は運用環境側モジュールで、repoには含めない。
            import urllib.request
            from dynamic_credentials import add_surrogate_to_request
            req = urllib.request.Request(f"https://{LIVE_HOST}/")
            add_surrogate_to_request(
                req, "custom.gemini", allowed_hosts=[LIVE_HOST])
            for k, v in req.headers.items():
                if k.lower() == "x-goog-api-key":
                    return v
            raise RuntimeError("surrogate header not attached")
        key = os.environ.get("GEMINI_API_KEY")
        if not key:
            raise RuntimeError("GEMINI_API_KEY is not set")
        return key

    # ---- transport ----
    def _open_tls(self, timeout):
        import os
        import socket
        import ssl
        import urllib.parse
        proxy = os.environ.get("https_proxy") or os.environ.get("HTTPS_PROXY")
        if proxy:
            p = urllib.parse.urlparse(proxy)
            raw = socket.create_connection((p.hostname, p.port or 8080), timeout)
            req = (f"CONNECT {LIVE_HOST}:443 HTTP/1.1\r\n"
                   f"Host: {LIVE_HOST}:443\r\n\r\n").encode()
            raw.sendall(req)
            resp = b""
            while b"\r\n\r\n" not in resp:
                chunk = raw.recv(4096)
                if not chunk:
                    break
                resp += chunk
            status = resp.split(b"\r\n", 1)[0].decode("iso-8859-1", "replace")
            if " 200" not in status:
                raw.close()
                raise ConnectionError(f"proxy CONNECT failed: {status}")
            # CONNECT応答の余りは通常無いが、あればTLS前に捨てられないので保持
            self._buf = resp.split(b"\r\n\r\n", 1)[1]
            if self._buf:
                raise ConnectionError("unexpected bytes after CONNECT response")
        else:
            raw = socket.create_connection((LIVE_HOST, 443), timeout)
        ctx = ssl.create_default_context()
        return ctx.wrap_socket(raw, server_hostname=LIVE_HOST)

    def _close_snapshot(self, kind, code=None, reason=""):
        """切断時点の状態を切り分け用にまとめる (handleはマスク)。"""
        now = time.monotonic()
        return {
            "kind": kind, "code": code, "reason": reason,
            "connected_s": (round(now - self.connected_at, 2)
                            if self.connected_at else None),
            "messages_received": self.messages_received,
            "last_message_kinds": list(self.last_message_kinds),
            "since_last_message_s": (round(now - self.last_message_at, 2)
                                     if self.last_message_at else None),
            "goaway": self.goaway,
            "resumable": self.resumable,
            "resumption_handle": mask_handle(self.resumption_handle),
        }

    def note_server_message(self, msg):
        """受信メッセージから再開handle・goAway・統計を更新する。

        sessionResumptionUpdate: resumable=TrueかつnewHandle非空の
        ときだけ最新handleを上書きする (公式仕様。生成途中は
        resumable=Falseで空handleが来る)。
        """
        self.messages_received += 1
        self.last_message_at = time.monotonic()
        self.last_message_kinds = list(msg.keys())
        upd = msg.get("sessionResumptionUpdate")
        if upd is not None:
            self.resumable = bool(upd.get("resumable"))
            if self.resumable and upd.get("newHandle"):
                self.resumption_handle = upd["newHandle"]
        if msg.get("goAway") is not None:
            self.goaway = msg["goAway"]
        return upd

    def _read_exact(self, n):
        with self._io_lock:
            while len(self._buf) < n:
                chunk = self.sock.recv(65536)
                if not chunk:
                    raise ConnectionError("connection closed by server")
                self._buf += chunk
            out, self._buf = self._buf[:n], self._buf[n:]
            return out

    def _read_until(self, marker):
        with self._io_lock:
            while marker not in self._buf:
                chunk = self.sock.recv(65536)
                if not chunk:
                    raise ConnectionError("connection closed during handshake")
                self._buf += chunk
            idx = self._buf.index(marker) + len(marker)
            out, self._buf = self._buf[:idx], self._buf[idx:]
            return out

    # ---- websocket framing (RFC6455 client) ----
    def _send_frame(self, opcode, payload: bytes):
        import os
        mask = os.urandom(4)
        header = bytes([0x80 | opcode])
        n = len(payload)
        if n < 126:
            header += bytes([0x80 | n])
        elif n < 65536:
            header += bytes([0x80 | 126]) + struct.pack(">H", n)
        else:
            header += bytes([0x80 | 127]) + struct.pack(">Q", n)
        masked = bytes(b ^ mask[i % 4] for i, b in enumerate(payload))
        with self._io_lock:
            self.sock.sendall(header + mask + masked)

    def _try_take_frame(self):
        """self._buf 先頭の1フレームを解析する。

        フレーム全体が揃っていなければ None を返し、self._buf を一切
        消費しない (タイムアウトで中断しても次回そのまま再開できる)。
        揃っていれば (fin, opcode, data) を返し1フレーム分消費する。
        """
        buf = self._buf
        if len(buf) < 2:
            return None
        b0, b1 = buf[0], buf[1]
        fin = bool(b0 & 0x80)
        opcode = b0 & 0x0F
        masked = bool(b1 & 0x80)
        n = b1 & 0x7F
        pos = 2
        if n == 126:
            if len(buf) < pos + 2:
                return None
            n = struct.unpack(">H", buf[pos:pos + 2])[0]
            pos += 2
        elif n == 127:
            if len(buf) < pos + 8:
                return None
            n = struct.unpack(">Q", buf[pos:pos + 8])[0]
            pos += 8
        mask = None
        if masked:
            if len(buf) < pos + 4:
                return None
            mask = buf[pos:pos + 4]
            pos += 4
        if len(buf) < pos + n:
            return None
        data = buf[pos:pos + n]
        if mask:
            data = bytes(b ^ mask[i % 4] for i, b in enumerate(data))
        self._buf = buf[pos + n:]
        return fin, opcode, data

    def _fill_buf(self):
        """ソケットから1回recvしてバッファに追加する (既存のソケットtimeout準拠)。"""
        chunk = self.sock.recv(65536)
        if not chunk:
            raise ConnectionError("connection closed by server")
        self._buf += chunk

    def _recv_frame(self):
        """1メッセージ分を返す (断片化・ping対応)。closeなら None。"""
        payload = b""
        while True:
            with self._io_lock:
                frame = self._try_take_frame()
                if frame is None:
                    self._fill_buf()
                    continue
                fin, opcode, data = frame
                if opcode == 0x9:      # ping -> pong
                    self._send_frame(0xA, data)
                    continue
                if opcode == 0x8:      # close
                    code = struct.unpack(">H", data[:2])[0] if len(data) >= 2 else None
                    reason = (data[2:].decode("utf-8", "replace")
                              if len(data) > 2 else "")
                    self.close_info = self._close_snapshot(
                        "ws_close_frame", code=code, reason=reason[:500])
                    self.ready = False
                    return None
                payload += data
                if fin:
                    return payload

    # ---- public API ----
    def connect(self, timeout=20):
        import hashlib
        import os
        self.sock = self._open_tls(timeout)
        self.sock.settimeout(timeout)
        key = base64.b64encode(os.urandom(16)).decode()
        lines = [
            f"GET {LIVE_PATH} HTTP/1.1",
            f"Host: {LIVE_HOST}",
            "Upgrade: websocket",
            "Connection: Upgrade",
            f"Sec-WebSocket-Key: {key}",
            "Sec-WebSocket-Version: 13",
            f"x-goog-api-key: {self._auth_header()}",
            "", "",
        ]
        with self._io_lock:
            self.sock.sendall("\r\n".join(lines).encode())
        head = self._read_until(b"\r\n\r\n").decode("iso-8859-1", "replace")
        status = head.split("\r\n", 1)[0]
        if " 101" not in status:
            body = self._buf.decode("utf-8", "replace")[:500]
            self.close()
            raise ConnectionError(f"WS handshake failed: {status} {body}")
        accept = base64.b64encode(hashlib.sha1(
            (key + "258EAFA5-E914-47DA-95CA-C5AB0DC85B11").encode()).digest()).decode()
        if accept not in head:
            self.close()
            raise ConnectionError("WS handshake: bad Sec-WebSocket-Accept")
        self._send_frame(0x1, json.dumps(self.setup).encode())
        msg = self.recv_json(timeout=timeout)
        if msg:
            self.note_server_message(msg)
        if not msg or "setupComplete" not in msg:
            close = self.close_info
            self.close()
            raise ConnectionError(
                f"setup not completed: {json.dumps(msg)[:500]} close={close}")
        self.ready = True
        self.connected_at = time.monotonic()
        return msg

    def send_json(self, obj):
        if not self.ready:
            raise ConnectionError("Live setup not completed yet")
        self._send_frame(0x1, json.dumps(obj).encode())

    def recv_json(self, timeout=None):
        """1メッセージ受信してJSONを返す。closeフレームなら None。

        受信は最大0.05秒のsliceでロックを解放しながら行うため、
        別スレッドの _send_frame が割り込める。タイムアウトしても
        受信バッファは保持され、次回呼び出しで再開できる。
        """
        import socket
        if timeout is not None:
            deadline = time.monotonic() + timeout
        else:
            try:
                sock_timeout = self.sock.gettimeout()
            except Exception:
                sock_timeout = None
            deadline = (None if sock_timeout is None
                        else time.monotonic() + sock_timeout)
        payload = None
        while payload is None:
            with self._io_lock:
                frame = self._try_take_frame()
                if frame is not None:
                    fin, opcode, data = frame
                    if opcode == 0x9:      # ping -> pong (RLock再入)
                        self._send_frame(0xA, data)
                        continue
                    if opcode == 0x8:      # close
                        code = (struct.unpack(">H", data[:2])[0]
                                if len(data) >= 2 else None)
                        reason = (data[2:].decode("utf-8", "replace")
                                  if len(data) > 2 else "")
                        self.close_info = self._close_snapshot(
                            "ws_close_frame", code=code, reason=reason[:500])
                        self.ready = False
                        self._frag_payload = b""
                        return None
                    self._frag_payload += data
                    if fin:
                        payload = self._frag_payload
                        self._frag_payload = b""
                    continue
                if deadline is not None:
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        raise socket.timeout("timed out")
                    slice_s = min(0.05, remaining)
                else:
                    slice_s = 0.05
                try:
                    self.sock.settimeout(slice_s)
                    chunk = self.sock.recv(65536)
                except (socket.timeout, TimeoutError):
                    chunk = None
                else:
                    if not chunk:
                        raise ConnectionError("connection closed by server")
                    self._buf += chunk
            if chunk is None and deadline is not None:
                if time.monotonic() >= deadline:
                    raise socket.timeout("timed out")
        msg = json.loads(payload.decode("utf-8"))
        self.note_server_message(msg)
        return msg

    def send_audio(self, pcm16k: bytes):
        """setup完了前は送らずFalseを返す (音声スレッドからの競合防止)。"""
        if not self.ready:
            return False
        self.send_json(build_audio_message(pcm16k))
        return True

    def send_text(self, text: str):
        self.send_json({"realtimeInput": {"text": text}})

    def send_client_turn(self, text: str):
        self.send_json({"clientContent": {
            "turns": [{"role": "user", "parts": [{"text": text}]}],
            "turnComplete": True}})

    def collect_turn(self, timeout=30):
        """turnComplete まで受信し (pcm24k, transcripts, first_audio_latency基準用時刻群) を返す。"""
        pcm = b""
        transcripts = []
        events = []
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            msg = self.recv_json(timeout=max(1, deadline - time.monotonic()))
            if msg is None:
                events.append(("close", time.monotonic()))
                break
            chunk, transcript, done = parse_server_message(msg)
            if chunk:
                if not pcm:
                    events.append(("first_audio", time.monotonic()))
                pcm += chunk
            if transcript:
                transcripts.append(transcript)
            if "serverContent" in msg and (msg["serverContent"].get("interrupted")):
                events.append(("interrupted", time.monotonic()))
            if done:
                events.append(("turn_complete", time.monotonic()))
                break
        return pcm, transcripts, events

    def close(self):
        self.ready = False
        if self.sock is not None:
            try:
                self._send_frame(0x8, b"")
            except Exception:
                pass
            try:
                self.sock.close()
            except Exception:
                pass
            self.sock = None


def connect_with_retry(job, attempts=3, backoff=(2, 4), client_factory=None,
                       log=None, sleep=time.sleep):
    """発信前のLive接続リトライ (上限付き)。

    setup失敗は一過性でも起こりうるため、発信前に限り最大attempts回
    試す。発信後はリトライせず、切断したら即hangupする側の責務。
    """
    factory = client_factory or (lambda: RealLiveClient(job))
    last_err = None
    for i in range(attempts):
        client = factory()
        try:
            client.connect()
            return client
        except Exception as e:
            last_err = e
            if log:
                log("live_connect_failed", f"attempt {i + 1}/{attempts}: {e}")
            try:
                client.close()
            except Exception:
                pass
            if i < attempts - 1:
                sleep(backoff[min(i, len(backoff) - 1)])
    raise ConnectionError(
        f"Live connect failed after {attempts} attempts: {last_err}")


class SessionController:
    """通話セッションの状態と AUTO-STOP を管理する。"""

    def __init__(self, live_client, max_seconds=MAX_CALL_SECONDS, clock=time.monotonic):
        self.live = live_client
        self.max_seconds = max_seconds
        self.clock = clock
        self.started_at = None
        self.stopped_reason = None

    def start(self):
        self.live.connect()
        self.started_at = self.clock()

    def elapsed(self):
        return 0 if self.started_at is None else self.clock() - self.started_at

    def check_auto_stop(self):
        if self.started_at is not None and self.elapsed() > self.max_seconds:
            self.stopped_reason = f"AUTO-STOP {self.max_seconds}秒超過"
            self.live.close()
            return True
        return False

    def feed_audio(self, pcm16k):
        if self.check_auto_stop():
            return False
        self.live.send_audio(pcm16k)
        return True
