#!/usr/bin/env python3
"""店舗発信用入口 (VM側)。jobs.py の承認ガード付きキューと統合。

運用フロー (発信は本人の明示承認後のみ):
  1. 登録:  python3 store_call.py enqueue --number 06XXXXXXXX \\
              --purpose "在庫確認" --question "○○120錠の在庫と値段"
            → 未承認ジョブを作成し、内容を表示する (発信しない)
  2. 承認:  python3 store_call.py approve --job ID
            → 本人が番号・用件・質問を確認して承認した印を付ける
  3. 確認:  python3 store_call.py show --job ID   (プロンプト含め表示)
  4. 発信:  python3 store_call.py dial --job ID --approved
            → DB上の承認 + CLIの --approved の両方が揃った場合のみ発信。
              未承認ジョブは jobs.transition が例外を投げ発信段階に進めない。
  結果 (文字起こし) はジョブに保存され、録音wav/記録mdも残る。

安全策: AI名乗り・確認のみ・予約/購入権限なし・復唱・断られたら即終了・
再発信なしは gemini_live.build_system_prompt の安全条項で強制される。
保留・無音は test_call.SilenceMonitor (45秒声かけ/75秒切断)。
かけ直しは jobs.MAX_ATTEMPTS (初回+1回) まで、各回とも承認必須。
"""
import argparse
import os
import re
import sqlite3
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from gemini_live import build_system_prompt, extract_vocabulary
from jobs import ApprovalRequired, InvalidTransition, JobQueue

NUMBER_RE = re.compile(r"^0\d{9,10}$")
HERE = os.path.dirname(os.path.abspath(__file__))
DEFAULT_DB = os.path.join(HERE, "jobs.db")


def store_job_dict(job):
    """jobs行 -> Live用job dict (台本プロンプト+想定語彙は自動生成)。"""
    return {"purpose": job["purpose"],
            "questions": job["questions"],
            "vocabulary": job.get("vocabulary") or []}


def build_store_prompt(job):
    return build_system_prompt(store_job_dict(job))


def cmd_enqueue(q, args):
    number = args.number.replace("-", "")
    if not NUMBER_RE.match(number):
        print(f"番号形式が不正です: {args.number} (日本国内形式のみ)")
        return 2
    if not args.question:
        print("質問リスト (--question) が最低1つ必要です")
        return 2
    vocab = ([args.store] if getattr(args, "store", None) else []) + \
        list(getattr(args, "vocab", None) or [])
    job_id = q.enqueue(number, args.purpose, args.question, approved=False,
                       vocabulary=vocab)
    print(f"ジョブ登録 (未承認): id={job_id}")
    print(f"  宛先: {number}")
    print(f"  用件: {args.purpose}")
    for question in args.question:
        print(f"  質問: {question}")
    print(f"  想定語彙: {extract_vocabulary(store_job_dict(q.get(job_id)))}")
    print("本人が内容を確認して承認したら:")
    print(f"  python3 store_call.py approve --job {job_id}")
    return 0


def cmd_approve(q, args):
    job = q.get(args.job)
    q.approve(args.job)
    print(f"承認済みにしました: id={args.job} 宛先={job['destination']} "
          f"用件={job['purpose']}")
    return 0


def cmd_show(q, args):
    job = q.get(args.job)
    print(f"id={job['id']} state={job['state']} "
          f"approved={job['approved']} attempts={job['attempts']}")
    print(f"宛先: {job['destination']}")
    print(f"用件: {job['purpose']}")
    for question in job["questions"]:
        print(f"質問: {question}")
    print("--- システムプロンプト ---")
    print(build_store_prompt(job))
    if job.get("transcript"):
        print("--- 文字起こし ---")
        print(job["transcript"])
    return 0


def _mark_failed(q, job_id, error, transcript=None):
    """talking以降の失敗を確実にfailedへ反映する (best effort)。"""
    try:
        if transcript is not None:
            q.transition(job_id, "failed", error=error,
                         transcript=transcript)
        else:
            q.fail(job_id, error)
    except Exception:
        pass


def cmd_dial(q, args, orchestrator_factory=None):
    """承認済みジョブのみ発信。orchestrator_factory はテスト差し替え用。"""
    if not args.approved:
        print("--approved が必要です (本人の発信前承認なしに発信しない)")
        return 2
    try:
        job = q.get(args.job)
    except KeyError:
        print(f"ジョブが存在しません: id={args.job}")
        return 2
    if not NUMBER_RE.match(job["destination"]):
        print(f"番号形式が不正です: {job['destination']}")
        return 2
    try:
        # 未承認なら ApprovalRequired でここで止まる (発信段階に進めない)
        q.transition(args.job, "dialing")
    except ApprovalRequired as e:
        print(f"発信不可: {e}")
        return 2
    except InvalidTransition as e:
        print(f"発信不可: {e}")
        return 2
    except sqlite3.OperationalError as e:
        print(f"発信不可: DBエラー: {e}")
        return 2
    try:
        q.transition(args.job, "talking")
    except (InvalidTransition, KeyError) as e:
        print(f"発信不可: {e}")
        return 2
    except sqlite3.OperationalError as e:
        print(f"発信不可: DBエラー: {e}")
        return 2
    transcript = None
    try:
        if orchestrator_factory is None:
            from test_call import Orchestrator
            orchestrator_factory = Orchestrator
        orch = orchestrator_factory(
            dial=True, approved=True, number=job["destination"],
            job=store_job_dict(job),
            save_prefix=f"store-call-{args.job}",
            title=f"店舗発信記録 job={args.job} 用件={job['purpose']}")
        rc = orch.run()
        transcript = orch.transcript_text()
        # 会話成立条件: ゲート解放+相手発話の文字起こし。無音・ゲート
        # 未解放は rc=0 でも done にしない (2026-12-20 store-call-2)。
        established_fn = getattr(orch, "conversation_established", None)
        if callable(established_fn):
            established = bool(established_fn())
        else:
            established = any(
                "] user:" in ln and ln.split("] user:", 1)[1].strip()
                for ln in transcript.splitlines())
        if rc == 0 and not established:
            reason = getattr(orch, "failure_reason", None) or "no_conversation"
            q.transition(args.job, "failed",
                         error=f"no_conversation: {reason}",
                         transcript=transcript)
            print(f"失敗: job={args.job} 会話不成立 ({reason})")
            return 1
        # 目的完了判定: 用件提示+相手回答+復唱到達 (または断り/留守電)。
        # 挨拶途中のLive切断等をdoneにしない (2026-12-20 job=6)。
        purpose_fn = getattr(orch, "purpose_completed", None)
        if rc == 0 and callable(purpose_fn) and not purpose_fn():
            stage = getattr(getattr(orch, "stage_tracker", None),
                            "stage", "unknown")
            q.transition(args.job, "failed",
                         error=f"purpose_incomplete:stage={stage}",
                         transcript=transcript)
            print(f"失敗: job={args.job} 目的未達 (stage={stage})")
            return 1
        if rc == 0:
            # 要約は文字起こしの相手発話抜粋 (判断・要約の確定はMuse側)
            user_lines = [ln for ln in transcript.splitlines()
                          if "] user:" in ln]
            summary = "\n".join(user_lines) or "(相手発話の文字起こしなし)"
            q.complete(args.job, transcript, summary)
            print(f"完了: job={args.job} "
                  f"記録 store-call-{args.job}-transcript.md")
            return 0
        reason = getattr(orch, "failure_reason", None)
        q.transition(args.job, "failed",
                     error=f"orchestrator rc={rc} {reason or ''}".strip(),
                     transcript=transcript)
        print(f"失敗: job={args.job} rc={rc} {reason or ''}")
        return 1
    except Exception as e:
        _mark_failed(q, args.job, f"orchestrator error: {e}", transcript)
        print(f"失敗: {e}")
        return 1


def main(argv=None):
    ap = argparse.ArgumentParser(description="店舗発信用入口 (承認必須)")
    ap.add_argument("--db", default=DEFAULT_DB)
    sub = ap.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("enqueue", help="未承認ジョブを登録 (発信しない)")
    p.add_argument("--number", required=True)
    p.add_argument("--purpose", required=True)
    p.add_argument("--question", action="append", default=[])
    p.add_argument("--store", help="想定店舗名 (認識バイアス用、任意)")
    p.add_argument("--vocab", action="append", default=[],
                   help="想定語彙の明示追加 (複数可、任意)")
    p = sub.add_parser("approve", help="本人の承認を記録")
    p.add_argument("--job", type=int, required=True)
    p = sub.add_parser("show", help="ジョブとプロンプトを表示")
    p.add_argument("--job", type=int, required=True)
    p = sub.add_parser("dial", help="承認済みジョブを発信 (--approved必須)")
    p.add_argument("--job", type=int, required=True)
    p.add_argument("--approved", action="store_true")
    args = ap.parse_args(argv)
    with JobQueue(args.db) as q:
        try:
            return {"enqueue": cmd_enqueue, "approve": cmd_approve,
                    "show": cmd_show, "dial": cmd_dial}[args.cmd](q, args)
        except KeyError as e:
            print(f"エラー: ジョブが存在しません: {e}")
            return 2
        except InvalidTransition as e:
            print(f"エラー: 遷移不可: {e}")
            return 2
        except sqlite3.OperationalError as e:
            print(f"エラー: DB操作失敗: {e}")
            return 2


if __name__ == "__main__":
    sys.exit(main())
